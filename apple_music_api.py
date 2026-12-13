import re
import os
import html
import math
import yaml
import time
import json
import httpx
import base64
import random
import socket
import struct
import sqlite3
import asyncio
import requests
import threading
import urllib.parse
import xml.etree.ElementTree as ET

from bs4 import BeautifulSoup
from difflib import SequenceMatcher
from cachetools import LRUCache, TTLCache
from typing import Dict, List, Any, Optional
import mv_stream

CONFIG_FILE = "config.yaml"
DEFAULT_CONFIG_YAML = """PORT: 8880
SOCKS5_PROXY_ENABLED: false
SOCKS5_PROXY: socks5h://192.168.1.5:6153
LYRICS_LANG: cn
MUSIC_U: 
WORKER_NODES:
- https://your1.workers.dev
- https://your2.workers.dev
- https://your3.workers.dev
developerToken: 
wrapper:
  url: http://127.0.0.1:7001
  device_id: ""
stream:
  quality: atmos
  fallback_quality: hi-res-lossless
  cleanup_time: 180
  storefront: cn
  regions:
  - cn
scrobble:
  enable: true
  listenbrainz:
    enable: true
    token: 2b4a3203-2eb4-4e1b-8582-164ae943bc76
  lastfm:
    enable: true
    api_key: 1c5b41a159184c5c9b884174cef1a7df
    api_secret: ab80bcd83d201fa81330918278216859
    username: ''
    password: ''
    session_key: 9egpnAE8xCcdUi_lCU5JlORMNe-QHz6k
"""

def ensure_config_file(config_path: str = CONFIG_FILE) -> dict:
    if not os.path.exists(config_path):
        try:
            with open(config_path, "w", encoding="utf-8") as f:
                f.write(DEFAULT_CONFIG_YAML)
        except Exception as e:
            print(f"⚠️ 自动生成 {config_path} 失败: {e}")
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except Exception:
        return yaml.safe_load(DEFAULT_CONFIG_YAML) or {}

_conf = ensure_config_file()
_wrapper_conf = _conf.get("wrapper") or {}
_wrapper_host = str(_wrapper_conf.get("host") or "").strip()
_wrapper_port = int(_wrapper_conf.get("port") or 7001)
WRAPPER_URL = str(_wrapper_conf.get("url") or "").strip().rstrip("/")
if not WRAPPER_URL:
    if _wrapper_host:
        WRAPPER_URL = _wrapper_host.rstrip("/") if _wrapper_host.startswith(("http://", "https://")) else f"http://{_wrapper_host}:{_wrapper_port}"
    else:
        WRAPPER_URL = "http://127.0.0.1:7001"
WRAPPER_DEVICE_ID = str(_wrapper_conf.get("device_id") or "").strip()
_stream_conf = _conf.get("stream") or {}
STREAM_QUALITY = str(_stream_conf.get("quality") or "atmos").strip().lower()
FALLBACK_QUALITY = str(_stream_conf.get("fallback_quality") or "hi-res-lossless").strip().lower()
STOREFRONT_REGIONS = _stream_conf.get("regions") or ["cn"]
DEFAULT_STOREFRONT = str(_stream_conf.get("storefront") or _conf.get("storefront") or "cn").strip().lower()
MUSIC_U = str(_conf.get("MUSIC_U") or "").strip()
WORKER_NODES = _conf.get("WORKER_NODES") or []
SOCKS5_PROXY_ENABLED = bool(_conf.get("SOCKS5_PROXY_ENABLED", False))
SOCKS5_PROXY = str(_conf.get("SOCKS5_PROXY") or "").strip()
LYRICS_LANG = str(_conf.get("LYRICS_LANG") or "").strip().lower()

FIXED_KEY_URI = "skd://itunes.apple.com/P000000000/s1/e1"

class NeteaseAPI:
    NETEASE_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Safari/537.36 Chrome/120.0.0.0 NeteaseMusicDesktop/3.0.0"
    NETEASE_REFERER = "https://music.163.com/"
    PLACEHOLDER_MUSIC_U = "YOUR_NETEASE_MUSIC_U"
    SEARCH_URL = "https://music.163.com/api/cloudsearch/pc"
    LYRIC_URL = "https://interface3.music.163.com/api/song/lyric"
    ARTIST_DESC_URL = "https://music.163.com/api/artist/desc"
    ARTIST_DETAIL_URL = "https://music.163.com/api/v1/artist/{artist_id}"
    ALBUM_DETAIL_URL = "https://music.163.com/api/v1/album/{album_id}"

    def __init__(self, music_u: str = ""):
        trimmed = str(music_u or "").strip()
        if not trimmed or trimmed == self.PLACEHOLDER_MUSIC_U:
            self.cookie_header = "os=pc; appver=8.9.75;"
        elif "MUSIC_U=" in trimmed:
            if "os=" in trimmed:
                self.cookie_header = trimmed
            else:
                self.cookie_header = f"{trimmed.rstrip(';')}; os=pc; appver=8.9.75;"
        elif "os=" in trimmed:
            self.cookie_header = f"MUSIC_U={trimmed}"
        else:
            self.cookie_header = f"MUSIC_U={trimmed.rstrip(';')}; os=pc; appver=8.9.75;"
        self.lyric_cache = LRUCache(maxsize=1000)
        self.artist_desc_cache = LRUCache(maxsize=500)
        self.album_desc_cache = LRUCache(maxsize=500)
        self._http_client: Optional[httpx.AsyncClient] = None

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = httpx.AsyncClient(
                timeout=10.0,
                limits=httpx.Limits(max_keepalive_connections=20, max_connections=40)
            )
        return self._http_client

    def _build_headers(self) -> dict:
        return {
            "User-Agent": self.NETEASE_UA,
            "Referer": self.NETEASE_REFERER,
            "Cookie": self.cookie_header
        }

    def _clean_text(self, text: str) -> str:
        stripped = re.sub(r'\(.*?\)|\[.*?\]', '', text or "")
        return " ".join(stripped.split()).lower()

    def _clean_lyric(self, text: str) -> str:
        if not text:
            return ""
        step1 = re.sub(r'\[by:.*?\]\r?\n?', '', text)
        step2 = re.sub(r'(?i)\[\d{2,}:\d{2}[\.:]\d{2,3}\].*?(?:www\.|\.net|\.com).*?\r?\n?', '', step1)
        step3 = re.sub(r'(?i)\[\d{2,}:\d{2}[\.:]\d{2,3}\].*?(?:翻译:|QQ:|微信:).*?\r?\n?', '', step2)
        step4 = re.sub(r'\[(\d{2,}:\d{2})[\.:](\d{2})\d+\]', r'[\1.\2]', step3)
        return step4.strip()

    def _parse_lrc_map(self, text: str) -> dict:
        parsed = {}
        pattern = re.compile(r'^\[(\d{2,}):(\d{2})(?:[\.:](\d{1,3}))?\](.*)')
        for line in text.splitlines():
            line = line.rstrip('\r')
            m = pattern.match(line)
            if m:
                m_str, s_str, ms_raw, val = m.groups()
                ms_padded = (ms_raw or "00").ljust(3, '0')
                ms_3 = ms_padded[:3]
                ms_2 = ms_padded[:2]
                time_ms = int(m_str) * 60000 + int(s_str) * 1000 + int(ms_3)
                tag = f"[{m_str}:{s_str}.{ms_2}]"
                parsed[time_ms] = (tag, val.strip())
        return parsed

    def _merge_lrc_and_tlyric(self, raw_lrc: str, raw_tlyric: str) -> str:
        lrc_text = self._clean_lyric(raw_lrc)
        tlyric_text = self._clean_lyric(raw_tlyric)
        if not lrc_text:
            return ""
        if not tlyric_text:
            return lrc_text
        orig = self._parse_lrc_map(lrc_text)
        if not orig:
            return lrc_text
        trans = self._parse_lrc_map(tlyric_text)
        all_times = sorted(set(orig.keys()) | set(trans.keys()))
        merged = []
        for t in all_times:
            o_tag, o_val = orig.get(t, ("", ""))
            t_tag, t_val = trans.get(t, ("", ""))
            tag = o_tag if o_tag else t_tag
            if o_val:
                merged.append(f"{tag}{o_val}")
            if t_val:
                merged.append(f"{tag}{t_val}")
        return "\n".join(merged)

    async def _search_songs(self, client: httpx.AsyncClient, keyword: str, limit: int = 20) -> list:
        form = {
            "s": keyword,
            "type": "1",
            "limit": str(limit),
            "offset": "0"
        }
        try:
            resp = await client.post(self.SEARCH_URL, headers=self._build_headers(), data=form)
            if resp.status_code == 200:
                return resp.json().get("result", {}).get("songs", []) or []
        except Exception:
            pass
        return []

    async def _fetch_raw_lyric(self, client: httpx.AsyncClient, song_id: str) -> Optional[dict]:
        form = {
            "id": str(song_id),
            "cp": "false",
            "tv": "0",
            "lv": "0",
            "rv": "0",
            "kv": "0",
            "yv": "0",
            "ytv": "0",
            "yrv": "0"
        }
        try:
            resp = await client.post(self.LYRIC_URL, headers=self._build_headers(), data=form)
            if resp.status_code == 200:
                data = resp.json()
                if data.get("code") == 200:
                    return data
        except Exception:
            pass
        return None

    async def search_and_get_lyrics(self, title: str, artist: str = "") -> str:
        title = re.sub(r'\([TQ]\)\s*', '', str(title or "")).strip()
        artist = re.sub(r'\([TQ]\)\s*', '', str(artist or "")).strip()
        if not title:
            return ""

        cache_key = f"{title.lower()}||{artist.lower()}"
        if cache_key in self.lyric_cache:
            cached = self.lyric_cache[cache_key]
            print(f"[Lyrics DEBUG] 来源: Netease (缓存命中) | title='{title}', artist='{artist}', len={len(cached)}")
            return cached

        target_title = self._clean_text(title)
        target_artist = self._clean_text(artist)
        search_query = f"{title} {artist}".strip()

        client = self._get_http_client()
        candidates = await self._search_songs(client, search_query, 20)
        if not candidates:
            print(f"[Lyrics DEBUG] Netease 搜索无结果: query='{search_query}'")
            return ""

        target_artist_words = target_artist.split()
        filtered = []
        for s in candidates:
            artist_names = " ".join(
                str(ar.get("name", "")) for ar in (s.get("ar") or [])
            ).lower()
            if target_artist_words and any(w in artist_names for w in target_artist_words):
                filtered.append(s)

        if not filtered:
            filtered = candidates

        best_song = None
        best_score = 0.0
        for s in filtered:
            s_name = self._clean_text(s.get("name", ""))
            score = SequenceMatcher(None, target_title, s_name).ratio()
            if target_title == s_name:
                score += 0.5
            elif target_title in s_name or s_name in target_title:
                score += 0.2
            if score > best_score:
                best_score = score
                best_song = s

        if not best_song or best_score < 0.55:
            print(f"[Lyrics DEBUG] Netease 匹配度过低 ({best_score:.2f}): title='{title}', artist='{artist}'")
            return ""

        best_id = str(best_song.get("id", ""))
        if not best_id:
            return ""
        best_clean_name = self._clean_text(best_song.get("name", ""))

        lyric_data = await self._fetch_raw_lyric(client, best_id)
        if not lyric_data:
            print(f"[Lyrics DEBUG] Netease 拉取歌词接口失败: netease_id={best_id}")
            return ""

        has_tlyric = bool((lyric_data.get("tlyric") or {}).get("lyric", "").strip())
        if not has_tlyric:
            for s in candidates[:5]:
                s_id = str(s.get("id", ""))
                if not s_id or s_id == best_id:
                    continue
                if self._clean_text(s.get("name", "")) == best_clean_name:
                    temp = await self._fetch_raw_lyric(client, s_id)
                    if temp and (temp.get("tlyric") or {}).get("lyric", "").strip():
                        lyric_data = temp
                        break

        lrc_text = (lyric_data.get("lrc") or {}).get("lyric", "") or ""
        tlyric_text = (lyric_data.get("tlyric") or {}).get("lyric", "") or ""
        final_lrc = self._merge_lrc_and_tlyric(lrc_text, tlyric_text)
        if final_lrc:
            self.lyric_cache[cache_key] = final_lrc
            print(f"[Lyrics DEBUG] 来源: Netease | netease_id={best_id}, title='{title}', artist='{artist}', len={len(final_lrc)}")
        else:
            print(f"[Lyrics DEBUG] Netease 返回空歌词: netease_id={best_id}, title='{title}', artist='{artist}'")
        return final_lrc

    async def get_comments(self, title: str, artist: str = "", start: int = 0) -> dict:
        empty_response = {
            "code": 200,
            "msg": "获取成功",
            "body": []
        }

        song_name = str(title or "").strip()
        singer_name = str(artist or "").strip()
        if not song_name:
            return empty_response

        primary_singer = ""
        if singer_name:
            primary_singer = re.split(r'[/,&]', singer_name)[0].strip()

        search_queries = []
        if singer_name:
            search_queries.append(f"{song_name} {singer_name}")
        if primary_singer and primary_singer != singer_name:
            search_queries.append(f"{song_name} {primary_singer}")
        search_queries.append(song_name)

        client = self._get_http_client()
        song_id = ""
        for query in search_queries:
            results = await self._search_songs(client, query, 1)
            if results:
                raw_id = results[0].get("id")
                if raw_id is not None and not isinstance(raw_id, bool):
                    sid = str(raw_id)
                    if sid:
                        song_id = sid
                        break

        if not song_id:
            return empty_response

        target_total = 100
        per_page = 20
        formatted_body = []
        seen_ids = set()
        last_time = 0
        headers = self._build_headers()

        current_offset = start
        while current_offset < start + target_total:
            url = f"https://music.163.com/api/v1/resource/comments/R_SO_4_{song_id}?limit={per_page}&offset={current_offset}"
            if last_time > 0:
                url += f"&before={last_time}"

            try:
                resp = await client.get(url, headers=headers)
                result = resp.json()
            except Exception:
                break

            if result.get("code") != 200:
                break

            if current_offset == start:
                hot_comments = result.get("hotComments") or []
                for c in hot_comments:
                    raw_cid = c.get("commentId")
                    cid = str(raw_cid) if raw_cid is not None and not isinstance(raw_cid, bool) else ""
                    if cid and cid not in seen_ids:
                        seen_ids.add(cid)
                        user = c.get("user") or {}
                        formatted_body.append({
                            "nick": user.get("nickname") or "匿名",
                            "avatarurl": user.get("avatarUrl") or "",
                            "content": f"🔥 [热评] {c.get('content') or ''}",
                            "praiseNum": int(c.get("likedCount") or 0),
                            "createTime": int(c.get("time") or 0) // 1000,
                            "commentId": cid
                        })

            comments = result.get("comments") or []
            norm_count = len(comments)
            added_this_round = 0

            for c in comments:
                raw_cid = c.get("commentId")
                cid = str(raw_cid) if raw_cid is not None and not isinstance(raw_cid, bool) else ""
                if cid and cid not in seen_ids:
                    seen_ids.add(cid)
                    added_this_round += 1
                    user = c.get("user") or {}
                    formatted_body.append({
                        "nick": user.get("nickname") or "匿名",
                        "avatarurl": user.get("avatarUrl") or "",
                        "content": c.get("content") or "",
                        "praiseNum": int(c.get("likedCount") or 0),
                        "createTime": int(c.get("time") or 0) // 1000,
                        "commentId": cid
                    })

            if comments:
                last_time = int(comments[-1].get("time") or 0)

            if (added_this_round == 0 and norm_count > 0) or not comments:
                break

            current_offset += per_page
            if current_offset < start + target_total:
                await asyncio.sleep(0.3)

        return {
            "code": 200,
            "msg": "获取成功",
            "body": formatted_body
        }

    async def _search_by_type(self, client: httpx.AsyncClient, keyword: str, search_type: str, limit: int = 15) -> dict:
        form = {
            "s": keyword,
            "type": str(search_type),
            "limit": str(limit),
            "offset": "0"
        }
        try:
            resp = await client.post(self.SEARCH_URL, headers=self._build_headers(), data=form)
            if resp.status_code == 200:
                return resp.json().get("result", {}) or {}
        except Exception:
            pass
        return {}

    async def search_and_get_artist_desc(self, artist_name: str) -> str:
        artist_name = re.sub(r'\([TQ]\)\s*', '', str(artist_name or "")).strip()
        if not artist_name:
            return ""

        cache_key = artist_name.lower()
        if cache_key in self.artist_desc_cache:
            return self.artist_desc_cache[cache_key]

        target_name = self._clean_text(artist_name)
        client = self._get_http_client()
        res = await self._search_by_type(client, artist_name, "100", 15)
        candidates = res.get("artists", []) or []
        if not candidates:
            return ""

        best_artist = None
        best_score = 0.0
        for ar in candidates:
            names = [str(ar.get("name") or "")]
            if ar.get("trans"):
                names.append(str(ar.get("trans")))
            for alias in (ar.get("alias") or []) + (ar.get("transNames") or []):
                if alias:
                    names.append(str(alias))
            cand_score = 0.0
            for n in names:
                cn = self._clean_text(n)
                if not cn:
                    continue
                score = SequenceMatcher(None, target_name, cn).ratio()
                if target_name == cn:
                    score += 0.5
                elif target_name in cn or cn in target_name:
                    score += 0.2
                if score > cand_score:
                    cand_score = score
            if cand_score > best_score:
                best_score = cand_score
                best_artist = ar

        if not best_artist or best_score < 0.6:
            return ""

        best_id = str(best_artist.get("id", ""))
        if not best_id:
            return ""

        final_desc = ""
        try:
            resp = await client.post(self.ARTIST_DESC_URL, headers=self._build_headers(), data={"id": best_id})
            if resp.status_code == 200:
                desc_data = resp.json()
                parts = []
                brief = str(desc_data.get("briefDesc") or "").strip()
                if brief:
                    parts.append(brief)
                for sec in (desc_data.get("introduction") or []):
                    ti = str(sec.get("ti") or "").strip()
                    txt = str(sec.get("txt") or "").strip()
                    if ti and txt:
                        parts.append(f"{ti}\n{txt}")
                    elif txt:
                        parts.append(txt)
                final_desc = "\n\n".join(parts).strip()
        except Exception:
            pass

        if not final_desc:
            try:
                resp = await client.get(self.ARTIST_DETAIL_URL.format(artist_id=best_id), headers=self._build_headers())
                if resp.status_code == 200:
                    final_desc = str((resp.json().get("artist") or {}).get("briefDesc") or "").strip()
            except Exception:
                pass

        if final_desc:
            self.artist_desc_cache[cache_key] = final_desc
        return final_desc

    async def search_and_get_album_desc(self, album_name: str, artist_name: str = "") -> str:
        album_name = re.sub(r'\([TQ]\)\s*', '', str(album_name or "")).strip()
        artist_name = re.sub(r'\([TQ]\)\s*', '', str(artist_name or "")).strip()
        if not album_name:
            return ""

        cache_key = f"{album_name.lower()}||{artist_name.lower()}"
        if cache_key in self.album_desc_cache:
            return self.album_desc_cache[cache_key]

        target_album = self._clean_text(album_name)
        target_artist = self._clean_text(artist_name)
        query = f"{album_name} {artist_name}".strip()

        client = self._get_http_client()
        res = await self._search_by_type(client, query, "10", 15)
        candidates = res.get("albums", []) or []
        if not candidates and artist_name:
            res = await self._search_by_type(client, album_name, "10", 15)
            candidates = res.get("albums", []) or []
        if not candidates:
            return ""

        target_artist_words = target_artist.split()
        filtered = []
        for al in candidates:
            ar_names = [str((al.get("artist") or {}).get("name") or "")]
            for ar in (al.get("artists") or []):
                ar_names.append(str(ar.get("name") or ""))
            joined_ar = " ".join(ar_names).lower()
            if target_artist_words and any(w in joined_ar for w in target_artist_words):
                filtered.append(al)

        if not filtered:
            filtered = candidates

        best_album = None
        best_score = 0.0
        for al in filtered:
            al_name = self._clean_text(al.get("name", ""))
            score = SequenceMatcher(None, target_album, al_name).ratio()
            if target_album == al_name:
                score += 0.5
            elif target_album in al_name or al_name in target_album:
                score += 0.2
            if score > best_score:
                best_score = score
                best_album = al

        if not best_album or best_score < 0.55:
            return ""

        best_id = str(best_album.get("id", ""))
        if not best_id:
            return ""

        final_desc = ""
        try:
            resp = await client.get(self.ALBUM_DETAIL_URL.format(album_id=best_id), headers=self._build_headers())
            if resp.status_code == 200:
                final_desc = str((resp.json().get("album") or {}).get("description") or "").strip()
        except Exception:
            pass

        if final_desc:
            self.album_desc_cache[cache_key] = final_desc
        return final_desc

class AppleMusicAPI:
    def __init__(self, storefront: str = DEFAULT_STOREFRONT):
        self.storefront = storefront
        self.base_url = "https://api.music.apple.com/v1"
        self.config_file = "config.yaml"
        self.token = ""
        self.token_expires = 0
        self.active_workers = [
            str(w).strip() for w in WORKER_NODES
            if str(w).strip()
            and "your-worker-" not in str(w)
            and not re.search(r"https?://your\d+\.workers\.dev", str(w), re.I)
        ]
        self.current_worker_idx = 0
        self.socks5_proxy_enabled = SOCKS5_PROXY_ENABLED
        self.socks5_proxy = SOCKS5_PROXY
        self.lyrics_lang = self._normalize_lyric_lang(LYRICS_LANG)
        self.netease = NeteaseAPI(MUSIC_U)
        
        self.lyric_cache = LRUCache(maxsize=1000)
        self.similar_albums_cache = TTLCache(maxsize=256, ttl=1800)
        self.similar_artists_cache = TTLCache(maxsize=500, ttl=1800)
        self.artist_albums_cache = TTLCache(maxsize=500, ttl=1800)
        self.artist_top_songs_cache = TTLCache(maxsize=256, ttl=1800)
        self.artist_videos_cache = TTLCache(maxsize=256, ttl=1800)
        self.music_video_cache = LRUCache(maxsize=1000)
        self.featured_videos_cache = TTLCache(maxsize=16, ttl=600)
        self.album_desc_cache = TTLCache(maxsize=500, ttl=3600)
        self.artist_desc_cache = TTLCache(maxsize=500, ttl=3600)
        self.genre_content_cache = TTLCache(maxsize=128, ttl=1800)
        self.genre_songs_cache = TTLCache(maxsize=128, ttl=1800)
        self.apple_playlist_cache = TTLCache(maxsize=256, ttl=1800)
        self.artist_name_id_cache = LRUCache(maxsize=2000)
        self.song_detail_cache = TTLCache(maxsize=2048, ttl=1800)
        self.album_detail_cache = TTLCache(maxsize=1024, ttl=1800)
        self.mv_rooms_cache_key = f"mv_rooms_v4_{self.storefront}"
        self._genres_mem: Optional[List[dict]] = None
        self._genre_name_to_id: Dict[str, str] = {}
        self._genre_id_to_meta: Dict[str, dict] = {}
        self._genre_md5_to_name: Dict[str, str] = {}
        
        self.data_cache_file = "data_cache.json"
        self.data_cache_lock = asyncio.Lock()
        self._file_cache_mem: Optional[Dict[str, Any]] = None
        self._inflight: Dict[str, asyncio.Task] = {}
        self._http_client: Optional[httpx.AsyncClient] = None
        self._worker_http_client: Optional[httpx.AsyncClient] = None
        self._direct_http_client: Optional[httpx.AsyncClient] = None
        self._media_user_token_cache = ""
        self._media_user_token_expires = 0.0
        self._media_user_token_lock = threading.Lock()
        
        self._ensure_valid_token()

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = httpx.AsyncClient(
                timeout=15.0,
                follow_redirects=True,
                limits=httpx.Limits(max_keepalive_connections=50, max_connections=100)
            )
        return self._http_client

    def _get_worker_client(self) -> httpx.AsyncClient:
        if self._worker_http_client is None or self._worker_http_client.is_closed:
            self._worker_http_client = self._build_worker_client(timeout=20.0)
        return self._worker_http_client

    def _get_direct_client(self) -> httpx.AsyncClient:
        if self._direct_http_client is None or self._direct_http_client.is_closed:
            self._direct_http_client = httpx.AsyncClient(
                timeout=15.0,
                verify=False,
                limits=httpx.Limits(max_keepalive_connections=30, max_connections=60)
            )
        return self._direct_http_client

    async def _dedupe(self, key: str, coro_factory):
        existing = self._inflight.get(key)
        if existing is not None and not existing.done():
            return await asyncio.shield(existing)
        task = asyncio.create_task(coro_factory())
        self._inflight[key] = task

        def _cleanup(t, k=key):
            if self._inflight.get(k) is t:
                self._inflight.pop(k, None)
            if not t.cancelled():
                t.exception()

        task.add_done_callback(_cleanup)
        return await asyncio.shield(task)

    def _load_file_cache_sync(self) -> Dict[str, Any]:
        if not os.path.exists(self.data_cache_file):
            return {}
        try:
            with open(self.data_cache_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_file_cache_sync(self, cache_db: Dict[str, Any]):
        tmp_path = f"{self.data_cache_file}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(cache_db, f, ensure_ascii=False)
        os.replace(tmp_path, self.data_cache_file)

    async def _read_file_cache(self, key: str, ttl_seconds: int):
        if self._file_cache_mem is None:
            async with self.data_cache_lock:
                if self._file_cache_mem is None:
                    self._file_cache_mem = await asyncio.to_thread(self._load_file_cache_sync)
        cached_item = self._file_cache_mem.get(key)
        if cached_item and (time.time() - cached_item.get("time", 0) < ttl_seconds):
            return cached_item.get("data")
        return None

    async def _write_file_cache(self, key: str, data: Any):
        slim_data = data
        if isinstance(data, list) and (key.startswith("top_albums_") or key.startswith("atmos_albums_")):
            slim_data = []
            for item in data:
                attr = item.get("attributes") or {}
                slim_item = {
                    "id": item.get("id"),
                    "type": item.get("type"),
                    "attributes": {
                        "name": attr.get("name") or "",
                        "artistName": attr.get("artistName") or "",
                        "artistUrl": attr.get("artistUrl") or "",
                        "artwork": attr.get("artwork") or {},
                        "releaseDate": attr.get("releaseDate") or "",
                        "trackCount": attr.get("trackCount") or 1,
                        "editorialNotes": attr.get("editorialNotes") or {},
                        "contentRating": attr.get("contentRating") or "",
                        "audioTraits": attr.get("audioTraits") or [],
                        "genreNames": attr.get("genreNames") or [],
                        "isSingle": bool(attr.get("isSingle", False)),
                        "upc": attr.get("upc") or ""
                    }
                }
                
                rels = item.get("relationships", {})
                if "artists" in rels:
                    slim_item["relationships"] = {"artists": rels["artists"]}
                    
                slim_data.append(slim_item)
                
        elif isinstance(data, dict) and key.startswith("artist_detail_"):
            attr = data.get("attributes", {})
            slim_data = {
                "id": data.get("id"),
                "type": data.get("type"),
                "attributes": {
                    "name": attr.get("name"),
                    "artwork": attr.get("artwork"),
                    "url": attr.get("url"),
                    "description": attr.get("description"),
                    "editorialNotes": attr.get("editorialNotes", {})
                }
            }

        async with self.data_cache_lock:
            if self._file_cache_mem is None:
                self._file_cache_mem = await asyncio.to_thread(self._load_file_cache_sync)
            self._file_cache_mem[key] = {"data": slim_data, "time": time.time()}
            snapshot = dict(self._file_cache_mem)
            try:
                await asyncio.to_thread(self._save_file_cache_sync, snapshot)
            except Exception as e:
                print(f"⚠️ [Cache] 写入 data_cache.json 失败: {e}")

    def _ensure_valid_token(self):
        current_time = time.time()
        
        if self.token and current_time < self.token_expires:
            return self.token

        if os.path.exists(self.config_file):
            try:
                with open(self.config_file, 'r', encoding='utf-8') as f:
                    cache_data = yaml.safe_load(f) or {}
                cached_token = cache_data.get("developerToken", "")
                cached_expires = float(cache_data.get("developerTokenExpiresAt", 0) or 0)
                if cached_token and current_time < cached_expires:
                    self.token = cached_token
                    self.token_expires = cached_expires
                    return self.token
            except Exception:
                pass

        print("🔄 正在自动从 Apple Music 获取全新 Bearer Token...")
        try:
            r = requests.get("https://music.apple.com", timeout=15)
            r.raise_for_status()
            
            import re
            js_path_match = re.search(
                r'/assets/index~[^/]+\.js',
                r.text
            )
            if not js_path_match: raise Exception("未找到包含Token的JS文件")

            js_url = "https://music.apple.com" + js_path_match.group(0)
            js_content_res = requests.get(js_url, timeout=15)
            js_content_res.raise_for_status()
            
            token_match = re.search(
                r'eyJ[A-Za-z0-9\-_=]+\.[A-Za-z0-9\-_=]+\.[A-Za-z0-9\-_=]+',
                js_content_res.text
            )
            if not token_match: raise Exception("JS文件中未匹配到Token")

            new_token = token_match.group(0)
            new_expires = current_time + 86400 * 7

            self.token = new_token
            self.token_expires = new_expires

            try:
                cfg_data = {}
                if os.path.exists(self.config_file):
                    with open(self.config_file, 'r', encoding='utf-8') as f:
                        cfg_data = yaml.safe_load(f) or {}
                cfg_data["developerToken"] = new_token
                cfg_data["developerTokenExpiresAt"] = new_expires
                with open(self.config_file, 'w', encoding='utf-8') as f:
                    yaml.safe_dump(cfg_data, f, allow_unicode=True, sort_keys=False)
            except Exception as e:
                print(f"⚠️ Token 缓存保存到 config.yaml 失败 (暂用内存维持运行): {e}")

            print("✅ 成功获取并缓存全新 Apple Music Token！")
            return self.token
            
        except Exception as e:
            print(f"❌ 自动获取 Token 失败: {e}")
            return self.token

    def _fetch_tokens_from_wrapper(self):
        try:
            resp = requests.get(f"{WRAPPER_URL}/token", timeout=15.0)
            if resp.status_code == 200:
                payload = resp.json()
                if isinstance(payload, dict) and payload.get("code", 0) == 0:
                    data = payload.get("data", payload)
                    if isinstance(data, dict):
                        return data
        except Exception as e:
            print(f"⚠️ [TOKEN] 请求 wrapper HTTP /token 失败: {e}")
        return {}

    def _get_media_user_token(self, target_storefront: str = "us", force_refresh: bool = False):
        now = time.time()
        if not force_refresh and self._media_user_token_cache and now < self._media_user_token_expires:
            return self._media_user_token_cache
        with self._media_user_token_lock:
            now = time.time()
            if not force_refresh and self._media_user_token_cache and now < self._media_user_token_expires:
                return self._media_user_token_cache
            device_data = self._fetch_tokens_from_wrapper()
            if isinstance(device_data, dict):
                token = (
                    device_data.get("music_token")
                    or device_data.get("media_user_token")
                    or device_data.get("media-user-token")
                    or ""
                )
                if token:
                    clean_tok = str(token).strip()
                    self._media_user_token_cache = clean_tok
                    self._media_user_token_expires = now + 300.0
                    return clean_tok
                print(f"[Lyrics DEBUG] wrapper 未返回 music_token | keys={list(device_data.keys())}")
        return ""
    
    @property
    def headers(self):
        self._ensure_valid_token()
        
        h = {
            "Origin": "https://music.apple.com",
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Default-User-Language": "zh-CN"
        }
        
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
            
        return h

    def _format_artwork(self, url: str) -> str:
        if not url: return ""
        return url.replace("{w}", "600").replace("{h}", "600").replace("{c}", "bb").replace("{f}", "jpg")

    def format_artwork(self, url: str) -> str:
        return self._format_artwork(url)

    def _hydrate_item_artists(self, item: dict, artists_map: dict):
        if not isinstance(item, dict):
            return
        rels = item.get("relationships")
        if not isinstance(rels, dict):
            return
        artists_data = (rels.get("artists") or {}).get("data")
        if not isinstance(artists_data, list):
            return
        for ref in artists_data:
            if not isinstance(ref, dict):
                continue
            aid = str(ref.get("id") or "").strip()
            if not aid or aid == "0":
                continue
            ref_attr = ref.get("attributes")
            name = str(ref_attr.get("name") or "").strip() if isinstance(ref_attr, dict) else ""
            if not name and isinstance(artists_map, dict):
                full_ar = artists_map.get(aid)
                if isinstance(full_ar, dict):
                    name = str((full_ar.get("attributes") or {}).get("name") or "").strip()
                    if name:
                        ref.setdefault("attributes", {})["name"] = name
            if name:
                self.artist_name_id_cache[name.lower()] = aid

    def split_artist_names(self, artist_name: str) -> List[str]:
        raw = str(artist_name or "").strip()
        if not raw:
            return []
        parts = [p.strip() for p in re.split(r'\s*(?:&|,|，|、)\s*', raw) if p.strip()]
        return parts or [raw]

    def parse_artists(
        self,
        artist_name: str,
        artists_data: Optional[list] = None,
        fallback_artist_id: Optional[str] = None,
        artist_url: str = ""
    ) -> List[Dict[str, str]]:
        raw_name = str(artist_name or "").strip()
        named_rel = []
        id_only_rel = []

        for a in (artists_data or []):
            if not isinstance(a, dict):
                continue
            aid = re.sub(r'^artist_', '', str(a.get("id") or "").strip())
            aname = str((a.get("attributes") or {}).get("name") or "").strip()
            if aid and aid != "0" and aname:
                self.artist_name_id_cache[aname.lower()] = aid
                named_rel.append({"id": f"artist_{aid}", "name": aname})
            elif aid and aid != "0":
                id_only_rel.append(aid)

        if not named_rel and not id_only_rel:
            fb_id = ""
            if fallback_artist_id:
                fb_str = str(fallback_artist_id).strip()
                if not fb_str.startswith("artist_name_"):
                    fb_id = re.sub(r'\D', '', fb_str)
            if not fb_id and artist_url:
                m = re.search(r'/artist/(?:[^/]+/)?(\d+)', str(artist_url))
                if m:
                    fb_id = m.group(1)
            if fb_id and fb_id != "0":
                id_only_rel.append(fb_id)

        if not raw_name or raw_name in ("Unknown", "Unknown Artist"):
            if named_rel:
                return named_rel
            if id_only_rel:
                return [{"id": f"artist_{id_only_rel[0]}", "name": raw_name or "Unknown Artist"}]
            return [{"id": "0", "name": raw_name or "Unknown Artist"}]

        def _make_entry(name_str: str) -> Dict[str, str]:
            cached_id = self.artist_name_id_cache.get(name_str.lower(), "")
            if cached_id:
                return {"id": f"artist_{cached_id}", "name": name_str}
            return {"id": f"artist_name_{urllib.parse.quote(name_str)}", "name": name_str}

        def _dedupe(items: List[Dict[str, str]]) -> List[Dict[str, str]]:
            out = []
            seen = set()
            for it in items:
                key = (it["id"], it["name"].lower())
                if key not in seen:
                    seen.add(key)
                    out.append(it)
            return out

        if named_rel:
            lower_chars = []
            lower_to_raw = []
            for raw_idx, ch in enumerate(raw_name):
                lc = ch.lower()
                lower_chars.append(lc)
                lower_to_raw.extend([raw_idx] * len(lc))
            raw_lower = "".join(lower_chars)
            lower_to_raw.append(len(raw_name))
            occupied = [False] * len(raw_name)
            matched_spans = []
            sep_chars = set("&,，、")
            sorted_rel = sorted(named_rel, key=lambda x: len(x["name"]), reverse=True)

            for item in sorted_rel:
                needle = item["name"].lower()
                if not needle:
                    continue
                search_from = 0
                while True:
                    idx = raw_lower.find(needle, search_from)
                    if idx == -1:
                        break
                    end = idx + len(needle)
                    if (
                        (idx > 0 and lower_to_raw[idx] == lower_to_raw[idx - 1])
                        or (end < len(raw_lower) and lower_to_raw[end] == lower_to_raw[end - 1])
                    ):
                        search_from = idx + 1
                        continue
                    raw_start = lower_to_raw[idx]
                    raw_end = lower_to_raw[end]
                    if raw_start < raw_end and not any(occupied[raw_start:raw_end]):
                        left_i = raw_start - 1
                        while left_i >= 0 and raw_name[left_i].isspace():
                            left_i -= 1
                        right_i = raw_end
                        while right_i < len(raw_name) and raw_name[right_i].isspace():
                            right_i += 1
                        left_ok = left_i < 0 or raw_name[left_i] in sep_chars
                        right_ok = right_i >= len(raw_name) or raw_name[right_i] in sep_chars
                        if left_ok and right_ok:
                            for p in range(raw_start, raw_end):
                                occupied[p] = True
                            matched_spans.append((raw_start, raw_end, item))
                            break
                    search_from = idx + 1

            if matched_spans:
                matched_spans.sort(key=lambda x: x[0])
                result = []
                cursor = 0
                for start, end, item in matched_spans:
                    gap = raw_name[cursor:start]
                    for part in self.split_artist_names(gap):
                        result.append(_make_entry(part))
                    result.append(item)
                    cursor = end
                tail = raw_name[cursor:]
                for part in self.split_artist_names(tail):
                    result.append(_make_entry(part))
                return _dedupe(result)

            parts = self.split_artist_names(raw_name)
            if len(parts) == len(named_rel):
                paired = []
                for part, rel_item in zip(parts, named_rel):
                    rid = rel_item["id"].replace("artist_", "")
                    if rid.isdigit():
                        self.artist_name_id_cache[part.lower()] = rid
                    paired.append({"id": rel_item["id"], "name": part})
                return _dedupe(paired)
            if len(named_rel) > 1:
                return _dedupe(named_rel)

        parts = self.split_artist_names(raw_name)
        if len(parts) == 1:
            if id_only_rel:
                self.artist_name_id_cache[parts[0].lower()] = id_only_rel[0]
                return [{"id": f"artist_{id_only_rel[0]}", "name": parts[0]}]
            if named_rel:
                rid = named_rel[0]["id"].replace("artist_", "")
                if rid.isdigit():
                    self.artist_name_id_cache[parts[0].lower()] = rid
                return [{"id": named_rel[0]["id"], "name": parts[0]}]
            return [_make_entry(parts[0])]

        if len(parts) == len(id_only_rel):
            paired = []
            for part, rid in zip(parts, id_only_rel):
                self.artist_name_id_cache[part.lower()] = rid
                paired.append({"id": f"artist_{rid}", "name": part})
            return _dedupe(paired)

        used_ids = set()
        resolved = []
        for part in parts:
            cid = self.artist_name_id_cache.get(part.lower(), "")
            if cid:
                used_ids.add(cid)
            resolved.append([part, cid])

        remaining_ids = [rid for rid in id_only_rel if rid not in used_ids]
        rem_idx = 0
        result = []
        for part, cid in resolved:
            if not cid and rem_idx < len(remaining_ids):
                cid = remaining_ids[rem_idx]
                rem_idx += 1
                self.artist_name_id_cache[part.lower()] = cid
            if cid:
                result.append({"id": f"artist_{cid}", "name": part})
            else:
                result.append({"id": f"artist_name_{urllib.parse.quote(part)}", "name": part})
        return _dedupe(result)

    async def resolve_artist_id_by_name(self, artist_name: str) -> str:
        clean_name = str(artist_name or "").strip()
        if not clean_name or clean_name in ("Unknown", "Unknown Artist", "Various Artists", "群星"):
            return ""
        key = clean_name.lower()
        if key in self.artist_name_id_cache:
            return self.artist_name_id_cache[key]

        async def _fetch():
            if key in self.artist_name_id_cache:
                return self.artist_name_id_cache[key]
            try:
                res = await self.search(clean_name, limit=5, types="artists")
                candidates = res.get("artists") or []
                if candidates:
                    matched = next(
                        (a for a in candidates if str((a.get("attributes") or {}).get("name") or "").strip().lower() == key),
                        None
                    )
                    if not matched:
                        top_name = str((candidates[0].get("attributes") or {}).get("name") or "").strip().lower()
                        if SequenceMatcher(None, key, top_name).ratio() >= 0.8 or key in top_name or top_name in key:
                            matched = candidates[0]
                    if matched:
                        rid = str(matched.get("id") or "").strip()
                        if rid:
                            self.artist_name_id_cache[key] = rid
                            return rid
            except Exception:
                pass
            self.artist_name_id_cache[key] = ""
            return ""

        return await self._dedupe(f"resolve_artist_id_{key}", _fetch)

    async def enrich_artists_ids(self, items: Any, wait_timeout: float = 1.2, max_sync: int = 6):
        pending = []

        def _collect(obj):
            if isinstance(obj, list):
                for el in obj:
                    _collect(el)
            elif isinstance(obj, dict):
                for field in ("artists", "albumArtists"):
                    arr = obj.get(field)
                    if isinstance(arr, list):
                        for entry in arr:
                            if isinstance(entry, dict) and str(entry.get("id", "")).startswith("artist_name_"):
                                pending.append(entry)
                parts = obj.get("participants")
                if isinstance(parts, dict):
                    for role_arr in parts.values():
                        if isinstance(role_arr, list):
                            for entry in role_arr:
                                if isinstance(entry, dict) and str(entry.get("id", "")).startswith("artist_name_"):
                                    pending.append(entry)
                for sub_key in ("songs", "song", "album", "albums"):
                    if sub_key in obj:
                        _collect(obj[sub_key])

        def _update(obj, name_to_id: Dict[str, str]):
            if isinstance(obj, list):
                for el in obj:
                    _update(el, name_to_id)
            elif isinstance(obj, dict):
                for field in ("artists", "albumArtists"):
                    arr = obj.get(field)
                    if isinstance(arr, list):
                        for entry in arr:
                            if isinstance(entry, dict) and str(entry.get("id", "")).startswith("artist_name_"):
                                rid = name_to_id.get(str(entry.get("name") or "").strip().lower())
                                if rid:
                                    entry["id"] = f"artist_{rid}"
                parts = obj.get("participants")
                if isinstance(parts, dict):
                    for role_arr in parts.values():
                        if isinstance(role_arr, list):
                            for entry in role_arr:
                                if isinstance(entry, dict) and str(entry.get("id", "")).startswith("artist_name_"):
                                    rid = name_to_id.get(str(entry.get("name") or "").strip().lower())
                                    if rid:
                                        entry["id"] = f"artist_{rid}"
                if isinstance(obj.get("artists"), list) and obj["artists"]:
                    first_aid = obj["artists"][0].get("id")
                    if first_aid and str(obj.get("artistId", "")).startswith("artist_name_"):
                        obj["artistId"] = first_aid
                    if first_aid and str(obj.get("artist_id", "")).startswith("artist_name_"):
                        obj["artist_id"] = first_aid
                if isinstance(obj.get("albumArtists"), list) and obj["albumArtists"]:
                    first_aaid = obj["albumArtists"][0].get("id")
                    if first_aaid and str(obj.get("albumArtistId", "")).startswith("artist_name_"):
                        obj["albumArtistId"] = first_aaid
                    if first_aaid and str(obj.get("album_artist_id", "")).startswith("artist_name_"):
                        obj["album_artist_id"] = first_aaid
                for sub_key in ("songs", "song", "album", "albums"):
                    if sub_key in obj:
                        _update(obj[sub_key], name_to_id)

        _collect(items)
        if not pending:
            return

        unique_names = list(dict.fromkeys(str(e.get("name") or "").strip() for e in pending if e.get("name")))
        if not unique_names:
            return

        cached_map = {}
        uncached_names = []
        for n in unique_names:
            k = n.lower()
            if k in self.artist_name_id_cache:
                if self.artist_name_id_cache[k]:
                    cached_map[k] = self.artist_name_id_cache[k]
            else:
                uncached_names.append(n)

        if cached_map:
            _update(items, cached_map)

        if not uncached_names:
            return

        async def _warm_names(names_list: List[str]):
            sem = asyncio.Semaphore(3)
            async def _one(name_str: str):
                async with sem:
                    return name_str, await self.resolve_artist_id_by_name(name_str)
            return await asyncio.gather(*(_one(n) for n in names_list), return_exceptions=True)

        def _spawn_bg(names_list: List[str]):
            if not names_list:
                return
            t = asyncio.create_task(_warm_names(names_list[:20]))
            def _done(task):
                if not task.cancelled():
                    try:
                        task.exception()
                    except Exception:
                        pass
            t.add_done_callback(_done)

        if wait_timeout <= 0 or max_sync <= 0:
            _spawn_bg(uncached_names)
            return

        sync_names = uncached_names[:max_sync]
        bg_names = uncached_names[max_sync:]
        _spawn_bg(bg_names)

        try:
            resolved_pairs = await asyncio.wait_for(_warm_names(sync_names), timeout=wait_timeout)
            new_map = {}
            for pair in resolved_pairs:
                if isinstance(pair, tuple) and len(pair) == 2 and pair[1]:
                    new_map[pair[0].lower()] = pair[1]
            if new_map:
                _update(items, new_map)
        except Exception:
            pass

    def _is_generic_apple_desc(self, text: str) -> bool:
        clean = re.sub(r'<[^>]+>', '', str(text or "")).strip()
        if not clean:
            return True
        lower = clean.lower()
        if "apple music" in lower:
            if any(p in lower for p in (
                "在 apple music 上收听", "在 apple music 上聆听", "在 apple music 上欣赏",
                "在 apple music 上播放", "在 apple music 播放", "apple music 上收听",
                "热门歌曲和专辑", "listen to ", "find top songs and albums",
                "songs. duration:", "song. duration:"
            )):
                return True
        if re.search(r'\d+\s*首歌曲[。.,，\s]*时长[:：]', clean):
            return True
        if re.search(r'\d+\s*songs?\.\s*duration:', lower):
            return True
        return False

    async def search(self, keyword: str, limit: int = 20, types: str = "songs,albums,artists") -> Dict[str, Any]:
        keyword = re.sub(r'\([TQ]\)\s*', '', keyword)
        safe_limit = min(limit, 25)
        url = f"https://amp-api.music.apple.com/v1/catalog/{self.storefront}/search"
        
        params = {
            "term": keyword,
            "limit": safe_limit,
            "types": types,
            "include": "artists,albums,composers", 
            "extend": "artists,composers",
            "l": "zh-CN"
        }

        client = self._get_http_client()
        resp = await client.get(url, headers=self.headers, params=params)
        if resp.status_code != 200:
            return {"songs": [], "albums": [], "artists": []}
        data = resp.json().get("results", {})
        return {
            "songs": data.get("songs", {}).get("data", []),
            "albums": data.get("albums", {}).get("data", []),
            "artists": data.get("artists", {}).get("data", [])
        }

    async def get_song_detail(self, song_id: str) -> dict:
        cache_key = f"{self.storefront}_{song_id}"
        cached = self.song_detail_cache.get(cache_key)
        if cached is not None:
            return cached

        async def _fetch():
            cached_again = self.song_detail_cache.get(cache_key)
            if cached_again is not None:
                return cached_again
            url = f"https://amp-api.music.apple.com/v1/catalog/{self.storefront}/songs/{song_id}?include=artists,albums,composers&extend=artists,composers,extendedAssetUrls"
            resp = await self._get_http_client().get(url, headers=self.headers, timeout=10.0)
            if resp.status_code != 200:
                raise Exception(f"Song not found (HTTP {resp.status_code})")
            data = resp.json().get("data", [{}])[0]
            if data:
                self.song_detail_cache[cache_key] = data
            return data

        return await self._dedupe(f"song_detail_{cache_key}", _fetch)

    async def get_album_detail(self, album_id: str) -> dict:
        cache_key = f"{self.storefront}_{album_id}"
        cached = self.album_detail_cache.get(cache_key)
        if cached is not None:
            return cached

        async def _fetch():
            cached_again = self.album_detail_cache.get(cache_key)
            if cached_again is not None:
                return cached_again
            client = self._get_http_client()
            url = f"https://amp-api.music.apple.com/v1/catalog/{self.storefront}/albums/{album_id}?include=artists,tracks,composers&extend=editorialNotes,tracks:composers"
            resp = await client.get(url, headers=self.headers, timeout=10.0)
            if resp.status_code == 200:
                data = resp.json().get("data", [])
                if data:
                    self.album_detail_cache[cache_key] = data[0]
                    return data[0]
            raise Exception(f"Album not found (HTTP {resp.status_code})")

        return await self._dedupe(f"album_detail_{cache_key}", _fetch)

    async def get_songs_by_ids(self, song_ids: list) -> list:
        if not song_ids:
            return []
        try:
            ids_str = ",".join(song_ids)
            url = f"https://amp-api.music.apple.com/v1/catalog/{self.storefront}/songs?ids={ids_str}&include=artists,albums,composers&extend=artists,composers"
            resp = await self._get_http_client().get(url, headers=self.headers, timeout=15.0)
            if resp.status_code == 200:
                return resp.json().get("data", [])
        except Exception as e:
            print(f"❌ [API] 批量获取曲目元数据失败: {e}")
        return []

    async def get_artist_detail(self, artist_id: str) -> dict:
        cache_key = f"artist_detail_{self.storefront}_{artist_id}"
        
        cached_data = await self._read_file_cache(cache_key, 3600)
        if cached_data:
            attr = cached_data.setdefault("attributes", {})
            if attr.get("description") and self._is_generic_apple_desc(attr.get("description")):
                attr["description"] = ""
            cached_name = str(attr.get("name", "") or "").strip()
            if cached_name:
                self.artist_name_id_cache[cached_name.lower()] = str(cached_data.get("id") or artist_id)
            return cached_data

        async def _fetch():
            cached_again = await self._read_file_cache(cache_key, 3600)
            if cached_again:
                return cached_again

            url = f"{self.base_url}/catalog/{self.storefront}/artists/{artist_id}?extend=editorialNotes"
            client = self._get_http_client()
            try:
                resp = await client.get(url, headers=self.headers, timeout=10.0)
                if resp.status_code != 200:
                    print(f"⚠️ [API] 歌手 ID {artist_id} 未找到，尝试网页检索...")
                    web_url = f"https://music.apple.com/{self.storefront}/artist/{artist_id}"
                    web_resp = await client.get(web_url, headers={'User-Agent': 'Mozilla/5.0'}, timeout=8.0)
                    if web_resp.status_code == 200:
                        m_id = re.search(r'apple-music-artist/(\d+)', web_resp.text)
                        if m_id and m_id.group(1) != artist_id:
                            print(f"🔄 发现新 ID: {m_id.group(1)}，重新获取...")
                            return await self.get_artist_detail(m_id.group(1))
                    return {}

                data = resp.json().get("data", [])
                artist_node = data[0] if data else {}
                
                if artist_node:
                    attr = artist_node.setdefault("attributes", {})
                    if attr.get("name"):
                        self.artist_name_id_cache[str(attr["name"]).strip().lower()] = str(artist_node.get("id") or artist_id)
                    await self._write_file_cache(cache_key, artist_node)
                            
                return artist_node
            except Exception as e:
                print(f"❌ [get_artist_detail] 内部异常: {e}")
                return {}

        return await self._dedupe(cache_key, _fetch)

    async def get_artist_description(self, artist_id: str, artist_data: dict = None) -> str:
        cache_key = f"{self.storefront}_{artist_id}"
        if artist_id and cache_key in self.artist_desc_cache:
            return self.artist_desc_cache[cache_key]

        async def _fetch():
            if artist_id and cache_key in self.artist_desc_cache:
                return self.artist_desc_cache[cache_key]

            local_artist_data = artist_data
            if local_artist_data is None and artist_id:
                local_artist_data = await self.get_artist_detail(artist_id)

            attr = (local_artist_data or {}).get("attributes", {})
            editorial = attr.get("editorialNotes") or {}
            desc = editorial.get("standard") or attr.get("description") or (local_artist_data or {}).get("description") or ""
            desc = re.sub(r'<[^>]+>', '', str(desc)).strip()
            if self._is_generic_apple_desc(desc):
                desc = ""

            if not desc and artist_id:
                detail_url = f"https://music.apple.com/{self.storefront}/artist/{artist_id}"
                web_headers = {
                    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
                    'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8'
                }
                try:
                    d_resp = await self._get_http_client().get(detail_url, headers=web_headers, timeout=6.0)
                    if d_resp.status_code == 200:
                        m_desc = re.search(r'"description":"([^"\\]*(?:\\.[^"\\]*)*)"', d_resp.text)
                        if m_desc:
                            try:
                                clean_desc = json.loads(f'"{m_desc.group(1)}"')
                                desc = html.unescape(clean_desc)
                            except Exception:
                                pass
                        desc = re.sub(r'<[^>]+>', '', str(desc)).strip()
                        if self._is_generic_apple_desc(desc):
                            desc = ""
                except Exception:
                    pass

            if not desc:
                artist_name = attr.get("name", "")
                if artist_name:
                    desc = await self.netease.search_and_get_artist_desc(artist_name)

            if not desc:
                short_desc = re.sub(r'<[^>]+>', '', str(editorial.get("short") or "")).strip()
                if not self._is_generic_apple_desc(short_desc):
                    desc = short_desc

            if artist_id:
                self.artist_desc_cache[cache_key] = desc
            return desc

        if artist_id:
            return await self._dedupe(f"artist_desc_{cache_key}", _fetch)
        return await _fetch()

    async def get_album_description(self, album_id: str, album_data: dict = None) -> str:
        cache_key = f"{self.storefront}_{album_id}"
        if album_id and cache_key in self.album_desc_cache:
            return self.album_desc_cache[cache_key]

        if album_data is None and album_id:
            try:
                album_data = await self.get_album_detail(album_id)
            except Exception:
                album_data = {}

        attr = (album_data or {}).get("attributes", {})
        editorial = attr.get("editorialNotes") or {}
        desc = editorial.get("standard") or attr.get("description") or ""
        desc = re.sub(r'<[^>]+>', '', str(desc)).strip()
        if self._is_generic_apple_desc(desc):
            desc = ""

        if not desc and album_id:
            detail_url = f"https://music.apple.com/{self.storefront}/album/{album_id}"
            web_headers = {
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
                'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8'
            }
            try:
                d_resp = await self._get_http_client().get(detail_url, headers=web_headers, timeout=8.0)
                if d_resp.status_code == 200:
                    m_desc = re.search(r'"description":"([^"\\]*(?:\\.[^"\\]*)*)"', d_resp.text)
                    if m_desc:
                        try:
                            clean_desc = json.loads(f'"{m_desc.group(1)}"')
                            desc = html.unescape(clean_desc)
                        except Exception:
                            pass
                    desc = re.sub(r'<[^>]+>', '', str(desc)).strip()
                    if self._is_generic_apple_desc(desc):
                        desc = ""
            except Exception:
                pass
        if not desc:
            album_name = attr.get("name", "")
            artist_name = attr.get("artistName", "")
            if album_name:
                desc = await self.netease.search_and_get_album_desc(album_name, artist_name)
        if not desc:
            short_desc = re.sub(r'<[^>]+>', '', str(editorial.get("short") or "")).strip()
            if not self._is_generic_apple_desc(short_desc):
                desc = short_desc
        if not desc and album_id and self.storefront != "us":
            try:
                us_url = f"https://amp-api.music.apple.com/v1/catalog/us/albums/{album_id}?extend=editorialNotes"
                us_resp = await self._get_http_client().get(us_url, headers=self.headers, timeout=8.0)
                if us_resp.status_code == 200:
                    us_data = us_resp.json().get("data", [])
                    if us_data:
                        us_notes = (us_data[0].get("attributes") or {}).get("editorialNotes") or {}
                        us_desc = re.sub(r'<[^>]+>', '', str(us_notes.get("standard") or us_notes.get("short") or "")).strip()
                        if not self._is_generic_apple_desc(us_desc):
                            desc = us_desc
            except Exception:
                pass
        if album_id:
            self.album_desc_cache[cache_key] = desc
        return desc

    async def get_similar_albums(self, album_id: str, max_pages: int = 3) -> list:
        cache_key = f"{self.storefront}_{album_id}"
        if cache_key in self.similar_albums_cache:
            return self.similar_albums_cache[cache_key]

        l_param = self._lang_param_for(self.storefront).split(",")[0]
        base_url = f"https://amp-api.music.apple.com/v1/catalog/{self.storefront}/albums/{album_id}/view/you-might-also-like"
        first_query = urllib.parse.urlencode({
            "l": l_param,
            "art[url]": "f",
            "extend": "artistUrl",
            "format[resources]": "map",
            "include[albums]": "artists",
            "include[songs]": "artists,composers",
            "limit": "20",
            "platform": "web"
        })
        fetch_url = f"{base_url}?{first_query}"

        results = []
        seen_ids = {str(album_id)}
        pages_fetched = 0

        client = self._get_http_client()
        while fetch_url and pages_fetched < max_pages:
            try:
                resp = await client.get(fetch_url, headers=self.headers)
                if resp.status_code != 200:
                    break
                payload = resp.json()
                resources = payload.get("resources", {}) or {}
                albums_map = resources.get("albums", {}) or {}
                artists_map = resources.get("artists", {}) or {}
                data_list = payload.get("data", []) or []

                for ref in data_list:
                    aid = str(ref.get("id", ""))
                    if not aid or aid in seen_ids:
                        continue
                    item = albums_map.get(aid) or (ref if ref.get("attributes") else None)
                    if item and item.get("attributes"):
                        self._hydrate_item_artists(item, artists_map)
                        seen_ids.add(aid)
                        results.append(item)

                for aid, item in albums_map.items():
                    aid_str = str(aid)
                    if aid_str not in seen_ids and item.get("attributes"):
                        self._hydrate_item_artists(item, artists_map)
                        seen_ids.add(aid_str)
                        results.append(item)

                next_href = payload.get("next") or ""
                if next_href:
                    next_full = next_href if next_href.startswith("http") else f"https://amp-api.music.apple.com{next_href}"
                    parsed = urllib.parse.urlsplit(next_full)
                    q_dict = dict(urllib.parse.parse_qsl(parsed.query))
                    q_dict.setdefault("l", l_param)
                    q_dict["art[url]"] = "f"
                    q_dict["extend"] = "artistUrl"
                    q_dict["format[resources]"] = "map"
                    q_dict["include[albums]"] = "artists"
                    q_dict["include[songs]"] = "artists,composers"
                    q_dict["limit"] = "25"
                    q_dict["platform"] = "web"
                    fetch_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(q_dict), ""))
                else:
                    fetch_url = ""
                pages_fetched += 1
            except Exception:
                break

        if results:
            self.similar_albums_cache[cache_key] = results
        return results

    async def get_artist_top_songs(self, artist_id: str, limit: int = 100) -> list:
        cache_key = f"{self.storefront}_{artist_id}"
        if cache_key in self.artist_top_songs_cache:
            return self.artist_top_songs_cache[cache_key][:limit]

        l_param = self._lang_param_for(self.storefront).split(",")[0]
        collection_id = f"artists_{artist_id}_default.marker.TopSongs"
        editorial_url = f"https://amp-api.music.apple.com/v1/editorial/{self.storefront}/canvas-shelves-collection/{collection_id}"
        params = {
            "l": l_param,
            "art[url]": "f",
            "extend": "plainEditorialNotes,seeAllDisplay",
            "format[resources]": "map",
            "include": "contents",
            "limit[contents]": "100",
            "omit[resource]": "autos",
            "platform": "web"
        }

        songs = []
        client = self._get_http_client()
        try:
            resp = await client.get(editorial_url, headers=self.headers, params=params)
            if resp.status_code == 200:
                payload = resp.json()
                resources = payload.get("resources", {}) or {}
                shelf_map = resources.get("canvas-shelves-collection", {}) or {}
                shelf = shelf_map.get(collection_id) or (next(iter(shelf_map.values()), {}) if shelf_map else {})
                content_refs = shelf.get("relationships", {}).get("contents", {}).get("data", []) or []
                songs_map = dict(resources.get("songs", {}) or {})

                ordered_ids = [
                    str(item.get("id")) for item in content_refs
                    if item.get("type") == "songs" and item.get("id")
                ]
                missing_ids = [
                    sid for sid in ordered_ids
                    if sid not in songs_map
                    or not songs_map[sid].get("attributes")
                    or not songs_map[sid].get("attributes", {}).get("artwork", {}).get("url")
                    or not songs_map[sid].get("relationships", {}).get("albums", {}).get("data")
                ]
                if missing_ids:
                    for i in range(0, len(missing_ids), 50):
                        fetched = await self.get_songs_by_ids(missing_ids[i:i + 50])
                        for s in fetched:
                            if s.get("id"):
                                songs_map[str(s["id"])] = s

                for sid in ordered_ids:
                    s_obj = songs_map.get(sid)
                    if s_obj and s_obj.get("attributes"):
                        songs.append(s_obj)
        except Exception:
            pass

        if not songs:
            try:
                fallback_url = f"https://amp-api.music.apple.com/v1/catalog/{self.storefront}/artists/{artist_id}/view/top-songs"
                fb_resp = await client.get(
                    fallback_url,
                    headers=self.headers,
                    params={"limit": "100", "include": "artists,albums,composers", "l": l_param}
                )
                if fb_resp.status_code == 200:
                    songs = fb_resp.json().get("data", []) or []
            except Exception:
                pass

        if songs:
            self.artist_top_songs_cache[cache_key] = songs
        return songs[:limit]

    async def get_similar_album_songs(self, album_id: str, count: int = 20) -> list:
        similar_albums = await self.get_similar_albums(album_id)
        if not similar_albums:
            return []

        picked_albums = random.sample(similar_albums, min(len(similar_albums), 15))
        album_ids = [str(al["id"]) for al in picked_albums if al.get("id")]
        if not album_ids:
            return []

        all_tracks = []
        seen_track_ids = set()

        client = self._get_http_client()
        for i in range(0, len(album_ids), 10):
            chunk = album_ids[i:i + 10]
            batch_url = f"https://amp-api.music.apple.com/v1/catalog/{self.storefront}/albums?ids={','.join(chunk)}&include=artists,tracks,composers"
            try:
                resp = await client.get(batch_url, headers=self.headers)
                if resp.status_code != 200:
                    continue
                for al in (resp.json().get("data", []) or []):
                    al_id = str(al.get("id", ""))
                    tracks = al.get("relationships", {}).get("tracks", {}).get("data", []) or []
                    for t in tracks:
                        tid = str(t.get("id", ""))
                        if not tid or tid in seen_track_ids or t.get("type") != "songs" or not t.get("attributes"):
                            continue
                        rels = t.setdefault("relationships", {})
                        if al_id and not rels.get("albums", {}).get("data"):
                            rels["albums"] = {"data": [{"id": al_id, "type": "albums"}]}
                        seen_track_ids.add(tid)
                        all_tracks.append(t)
            except Exception:
                continue

        if not all_tracks:
            return []

        return random.sample(all_tracks, min(count, len(all_tracks)))

    async def get_artist_albums(self, artist_id: str, limit: int = 100, offset: int = 0) -> list:
        cache_key = f"{self.storefront}_{artist_id}_{limit}_{offset}"
        if cache_key in self.artist_albums_cache:
            return self.artist_albums_cache[cache_key]

        async def _fetch():
            if cache_key in self.artist_albums_cache:
                return self.artist_albums_cache[cache_key]
            url = f"https://amp-api.music.apple.com/v1/catalog/{self.storefront}/artists/{artist_id}/albums"
            params = {"limit": limit, "offset": offset, "include": "artists"}
            resp = await self._get_http_client().get(url, headers=self.headers, params=params, timeout=15.0)
            if resp.status_code != 200:
                return []
            data = resp.json().get("data", [])
            self.artist_albums_cache[cache_key] = data
            return data

        return await self._dedupe(f"artist_albums_{cache_key}", _fetch)

    async def get_artist_music_videos(self, artist_id: str, max_pages: int = 8) -> list:
        cache_key = f"{self.storefront}_{artist_id}"
        if cache_key in self.artist_videos_cache:
            return self.artist_videos_cache[cache_key]

        async def _fetch():
            if cache_key in self.artist_videos_cache:
                return self.artist_videos_cache[cache_key]

            videos = []
            seen_ids = set()
            offset = 0
            pages_fetched = 0
            got_ok = False
            client = self._get_http_client()
            while pages_fetched < max_pages:
                url = f"https://amp-api.music.apple.com/v1/catalog/{self.storefront}/artists/{artist_id}/music-videos"
                params = {"limit": 25, "offset": offset}
                try:
                    resp = await client.get(url, headers=self.headers, params=params)
                    if resp.status_code != 200:
                        if resp.status_code == 404:
                            got_ok = True
                        break
                    got_ok = True
                    payload = resp.json()
                    data = payload.get("data", []) or []
                    if not data:
                        break
                    for item in data:
                        vid = str(item.get("id", ""))
                        if not vid or vid in seen_ids:
                            continue
                        seen_ids.add(vid)
                        self.music_video_cache[vid] = item
                        videos.append(item)
                    next_href = payload.get("next") or ""
                    if not next_href:
                        break
                    m_off = re.search(r'offset=(\d+)', next_href)
                    if m_off:
                        next_offset = int(m_off.group(1))
                        if next_offset <= offset:
                            break
                        offset = next_offset
                    else:
                        if len(data) < 25:
                            break
                        offset += len(data)
                    pages_fetched += 1
                except Exception:
                    break

            videos.sort(key=lambda x: str(x.get("attributes", {}).get("releaseDate") or ""), reverse=True)
            if got_ok:
                self.artist_videos_cache[cache_key] = videos
            return videos

        return await self._dedupe(f"artist_videos_{cache_key}", _fetch)

    async def get_music_video_detail(self, video_id: str) -> dict:
        vid = str(video_id)
        if vid in self.music_video_cache:
            return self.music_video_cache[vid]

        client = self._get_http_client()
        url = f"https://amp-api.music.apple.com/v1/catalog/{self.storefront}/music-videos/{vid}?include=artists&extend=extendedAssetUrls"
        try:
            resp = await client.get(url, headers=self.headers, timeout=10.0)
            if resp.status_code == 200:
                data = resp.json().get("data", [])
                if data:
                    self.music_video_cache[vid] = data[0]
                    return data[0]
        except Exception:
            pass
        return {}

    async def get_featured_music_videos(self, limit: int = 100) -> list:
        cache_key = f"{self.storefront}_featured_mvs"
        if cache_key in self.featured_videos_cache:
            return self.featured_videos_cache[cache_key][:limit]

        async def _fetch():
            if cache_key in self.featured_videos_cache:
                return self.featured_videos_cache[cache_key]

            client = self._get_http_client()
            lang = self._lang_param_for(self.storefront).split(",")[0]
            videos = []
            seen_ids = set()

            try:
                chart_url = f"https://amp-api.music.apple.com/v1/catalog/{self.storefront}/charts"
                resp = await client.get(
                    chart_url,
                    headers=self.headers,
                    params={"types": "music-videos", "limit": "50", "l": lang, "include": "artists"}
                )
                if resp.status_code == 200:
                    charts = resp.json().get("results", {}).get("music-videos", []) or []
                    for ch in charts:
                        for item in (ch.get("data") or []):
                            vid = str(item.get("id", ""))
                            if vid and vid not in seen_ids and item.get("attributes"):
                                seen_ids.add(vid)
                                self.music_video_cache[vid] = item
                                videos.append(item)
            except Exception:
                pass

            if len(videos) < 20:
                for kw in ("Official", "MV", "Live"):
                    try:
                        search_url = f"https://amp-api.music.apple.com/v1/catalog/{self.storefront}/search"
                        resp = await client.get(
                            search_url,
                            headers=self.headers,
                            params={"term": kw, "types": "music-videos", "limit": "25", "l": lang, "include": "artists"}
                        )
                        if resp.status_code == 200:
                            items = resp.json().get("results", {}).get("music-videos", {}).get("data", []) or []
                            for item in items:
                                vid = str(item.get("id", ""))
                                if vid and vid not in seen_ids and item.get("attributes"):
                                    seen_ids.add(vid)
                                    self.music_video_cache[vid] = item
                                    videos.append(item)
                    except Exception:
                        continue
                    if len(videos) >= limit:
                        break

            if videos:
                self.featured_videos_cache[cache_key] = videos
            return videos

        res = await self._dedupe(f"featured_mvs_{cache_key}", _fetch)
        return res[:limit]

    def _get_worker_url(self) -> str:
        if not self.active_workers:
            return "https://amp-api.music.apple.com/v1"
        idx = self.current_worker_idx % len(self.active_workers)
        base = self.active_workers[idx].rstrip("/")
        if base.endswith("/v1"):
            return base
        return f"{base}/v1"

    def _rotate_worker(self):
        if len(self.active_workers) <= 1:
            return
        old_idx = self.current_worker_idx
        self.current_worker_idx = (self.current_worker_idx + 1) % len(self.active_workers)
        print(f"⚠️ [Worker] 节点 {old_idx} 故障/限流，切换至节点 {self.current_worker_idx} ({self.active_workers[self.current_worker_idx]})")

    def _normalize_lyric_lang(self, lang: str) -> str:
        val = str(lang or "").strip().lower()
        if not val:
            return ""
        sf_pairs = [
            ("jp", "jp"), ("ja", "jp"), ("tw", "tw"), ("hant", "tw"), ("hk", "hk"), ("mo", "mo"),
            ("kr", "kr"), ("ko", "kr"), ("us", "us"), ("gb", "gb"), ("ca", "ca"), ("au", "au"),
            ("nz", "nz"), ("sg", "sg"), ("my", "my"), ("in", "in"), ("fr", "fr"), ("de", "de"),
            ("ch", "ch"), ("at", "at"), ("es", "es"), ("mx", "mx"), ("ar", "ar"), ("cl", "cl"),
            ("co", "co"), ("it", "it"), ("ru", "ru"), ("pt", "pt"), ("br", "br"), ("nl", "nl"),
            ("se", "se"), ("no", "no"), ("dk", "dk"), ("fi", "fi"), ("pl", "pl"), ("tr", "tr"),
            ("id", "id"), ("th", "th"), ("vn", "vn"), ("vi", "vn"), ("sa", "sa"), ("ae", "ae"),
            ("cn", "cn"), ("hans", "cn")
        ]
        exact = dict(sf_pairs)
        if val in exact:
            return exact[val]
        m = re.search(r'(?i)[a-z]{2}-([a-z]{2})', val)
        if m:
            region = m.group(1).lower()
            if region in exact:
                return exact[region]
        for k, v in sf_pairs:
            if k in val:
                return v
        return val

    def _lang_param_for(self, sf: str) -> str:
        lang_map = {
            "cn": "zh-Hans-CN,zh-Hans;q=0.9",
            "tw": "zh-Hant-TW,zh-Hant;q=0.9",
            "hk": "zh-Hant-HK,zh-Hant;q=0.9",
            "mo": "zh-Hant-HK,zh-Hant;q=0.9",
            "jp": "ja-JP,ja;q=0.9",
            "kr": "ko-KR,ko;q=0.9",
            "us": "en-US,en;q=0.9",
            "gb": "en-GB,en;q=0.9",
            "ca": "en-CA,fr-CA;q=0.9",
            "au": "en-AU,en;q=0.9",
            "nz": "en-NZ,en;q=0.9",
            "sg": "en-SG,zh-Hans-SG;q=0.9",
            "my": "ms-MY,en-MY;q=0.9",
            "in": "en-IN,hi-IN;q=0.9",
            "fr": "fr-FR,fr;q=0.9",
            "de": "de-DE,de;q=0.9",
            "ch": "de-CH,fr-CH,it-CH;q=0.9",
            "at": "de-AT,de;q=0.9",
            "es": "es-ES,es;q=0.9",
            "mx": "es-MX,es;q=0.9",
            "ar": "es-419,es;q=0.9",
            "cl": "es-419,es;q=0.9",
            "co": "es-419,es;q=0.9",
            "it": "it-IT,it;q=0.9",
            "pt": "pt-PT,pt;q=0.9",
            "br": "pt-BR,pt;q=0.9",
            "ru": "ru-RU,ru;q=0.9",
            "nl": "nl-NL,nl;q=0.9",
            "se": "sv-SE,sv;q=0.9",
            "no": "nb-NO,no;q=0.9",
            "dk": "da-DK,da;q=0.9",
            "fi": "fi-FI,fi;q=0.9",
            "pl": "pl-PL,pl;q=0.9",
            "tr": "tr-TR,tr;q=0.9",
            "id": "id-ID,id;q=0.9",
            "th": "th-TH,th;q=0.9",
            "vn": "vi-VN,vi;q=0.9",
            "sa": "ar-SA,en-US;q=0.9",
            "ae": "ar-SA,en-US;q=0.9"
        }
        return lang_map.get(sf, "en-US,en;q=0.9")

    def _target_prefix_for(self, sf: str) -> str:
        prefix_map = {
            "jp": "ja",
            "kr": "ko",
            "fr": "fr",
            "ca": "fr",
            "de": "de",
            "ch": "de",
            "at": "de",
            "es": "es",
            "mx": "es",
            "ar": "es",
            "cl": "es",
            "co": "es",
            "it": "it",
            "ru": "ru",
            "br": "pt",
            "pt": "pt",
            "nl": "nl",
            "se": "sv",
            "no": "nb",
            "dk": "da",
            "fi": "fi",
            "pl": "pl",
            "tr": "tr",
            "id": "id",
            "th": "th",
            "vn": "vi",
            "my": "ms",
            "sa": "ar",
            "ae": "ar"
        }
        return prefix_map.get(sf, "en")

    def _build_worker_client(self, timeout: float = 10.0) -> httpx.AsyncClient:
        if self.socks5_proxy_enabled and self.socks5_proxy:
            proxy_url = self.socks5_proxy
            if "://" not in proxy_url:
                proxy_url = f"socks5h://{proxy_url}"
            try:
                return httpx.AsyncClient(timeout=timeout, proxy=proxy_url, verify=False)
            except TypeError:
                pass
            except ValueError:
                if proxy_url.lower().startswith("socks5h://"):
                    try:
                        return httpx.AsyncClient(timeout=timeout, proxy="socks5://" + proxy_url[10:], verify=False)
                    except Exception as e:
                        print(f"[Lyrics DEBUG] 初始化 SOCKS5 代理客户端失败: {e}")
                        return httpx.AsyncClient(timeout=timeout, verify=False)
            except Exception as e:
                print(f"[Lyrics DEBUG] 初始化 SOCKS5 代理客户端失败 ({proxy_url}): {e}")
                return httpx.AsyncClient(timeout=timeout, verify=False)
            try:
                return httpx.AsyncClient(timeout=timeout, proxies=proxy_url, verify=False)
            except ValueError:
                if proxy_url.lower().startswith("socks5h://"):
                    try:
                        return httpx.AsyncClient(timeout=timeout, proxies="socks5://" + proxy_url[10:], verify=False)
                    except Exception as e:
                        print(f"[Lyrics DEBUG] 初始化 SOCKS5 代理客户端失败: {e}")
                        return httpx.AsyncClient(timeout=timeout, verify=False)
            except Exception as e:
                print(f"[Lyrics DEBUG] 初始化 SOCKS5 代理客户端失败 ({proxy_url}): {e}")
                return httpx.AsyncClient(timeout=timeout, verify=False)
        return httpx.AsyncClient(timeout=timeout, verify=False)

    async def _lyric_safe_get(self, worker_client: httpx.AsyncClient, direct_client: httpx.AsyncClient, path: str, headers: dict, params: dict):
        if self.active_workers:
            worker_headers = dict(headers)
            worker_headers["X-Target-Host"] = "amp-api.music.apple.com"
            max_retries = len(self.active_workers)
            for _ in range(max_retries):
                url_base = self._get_worker_url()
                full_url = f"{url_base}{path}"
                try:
                    resp = await worker_client.get(full_url, headers=worker_headers, params=params)
                    if resp.status_code == 200:
                        return resp, f"worker:{url_base}"
                    snippet = resp.text[:160].replace("\n", " ")
                    print(f"[Lyrics DEBUG] Worker 返回非200: url={full_url}, status={resp.status_code}, body={snippet}")
                    if resp.status_code in (429, 502, 503, 504):
                        if len(self.active_workers) > 1:
                            self._rotate_worker()
                            continue
                        break
                    break
                except Exception as e:
                    print(f"[Lyrics DEBUG] Worker 请求异常: url={full_url}, err={e}")
                    if len(self.active_workers) > 1:
                        self._rotate_worker()
                        continue
                    break
        direct_url = f"https://amp-api.music.apple.com/v1{path}"
        try:
            resp = await direct_client.get(direct_url, headers=headers, params=params)
            if resp.status_code != 200:
                snippet = resp.text[:160].replace("\n", " ")
                print(f"[Lyrics DEBUG] Apple 直连返回非200: url={direct_url}, status={resp.status_code}, body={snippet}")
            return resp, "direct"
        except Exception as e:
            print(f"[Lyrics DEBUG] Apple 直连请求异常: url={direct_url}, err={e}")
            return None, "direct"

    def _extract_spatial_lyric_offset(self, ttml: str) -> float:
        for match in re.finditer(r'(?is)<audio\b([^>]*)>', ttml):
            attrs = match.group(1)
            if re.search(r'''(?i)\brole\s*=\s*["']spatial["']''', attrs):
                off_match = re.search(r'''(?i)\blyricOffset\s*=\s*["']([^"']+)["']''', attrs)
                if off_match:
                    try:
                        val = float(off_match.group(1).strip().rstrip("s"))
                        if math.isfinite(val):
                            return val
                    except Exception:
                        pass
        return 0.0

    async def get_lyrics(self, song_id: str, client_storefront: str = None, title: str = "", artist: str = "", is_atmos: Optional[bool] = None) -> str:
        target_sf = self._normalize_lyric_lang(client_storefront) if client_storefront else (self.lyrics_lang or self.storefront)
        use_atmos = stream_engine.is_track_atmos(song_id) if is_atmos is None else bool(is_atmos)
        cache_key = f"{song_id}_{target_sf}_{use_atmos}"
        if cache_key in self.lyric_cache:
            cached_src, cached_lrc = self.lyric_cache[cache_key]
            print(f"[Lyrics DEBUG] 来源: {cached_src} (缓存命中) | song_id={song_id}, lang={target_sf}, atmos={use_atmos}, len={len(cached_lrc)}")
            return cached_lrc

        storefronts = []
        if self.storefront:
            storefronts.append(self.storefront)
        if target_sf and target_sf not in storefronts:
            storefronts.append(target_sf)
        if "us" not in storefronts: 
            storefronts.append("us")
            
        lrc_types = ["syllable-lyrics", "lyrics"]
        lang_param = self._lang_param_for(target_sf)
        my_media_user_token = await asyncio.to_thread(self._get_media_user_token, self.storefront)
        print(f"[Lyrics DEBUG] 开始获取歌词 | song_id={song_id}, target_lang={target_sf}, atmos={use_atmos}, l={lang_param}, storefronts={storefronts}, wrapper_token_len={len(my_media_user_token)}, proxy={self.socks5_proxy if self.socks5_proxy_enabled else 'off'}")
        # 打印 Media-User-Token
        #print(f"[Lyrics DEBUG] Media-User-Token: {my_media_user_token}")

        req_headers = dict(self.headers)
        if my_media_user_token and len(my_media_user_token) > 40:
            req_headers["Music-User-Token"] = my_media_user_token
            req_headers["Media-User-Token"] = my_media_user_token
            req_headers["Cookie"] = f"media-user-token={my_media_user_token}"
            
        worker_client = self._get_worker_client()
        direct_client = self._get_direct_client()
        for sf in storefronts:
            for ltype in lrc_types:
                path = f"/catalog/{sf}/songs/{song_id}/{ltype}"
                params = {
                    "l": lang_param,
                    "extend": "ttmlLocalizations"
                }

                try:
                    resp, via = await self._lyric_safe_get(worker_client, direct_client, path, req_headers, params)
                    if resp and resp.status_code == 200:
                        data = resp.json().get("data", [])
                        if not data:
                            print(f"[Lyrics DEBUG] Apple 200 但 data 为空 | sf={sf}, type={ltype}, via={via}")
                            continue

                        attrs = data[0].get("attributes", {})
                        ttml_val = attrs.get("ttmlLocalizations") or attrs.get("ttml", "")
                        if isinstance(ttml_val, dict):
                            ttml = (
                                ttml_val.get(target_sf)
                                or ttml_val.get("cn")
                                or ttml_val.get("en")
                                or next(iter(ttml_val.values()), "")
                            )
                        else:
                            ttml = ttml_val if isinstance(ttml_val, str) else ""
                        if not ttml:
                            print(f"[Lyrics DEBUG] Apple 200 但 ttml 为空 | sf={sf}, type={ltype}, via={via}")
                            continue

                        offset_sec = self._extract_spatial_lyric_offset(ttml) if use_atmos else 0.0
                        final_lrc = self._parse_ttml_to_lrc(ttml, target_sf, offset_sec)
                        if final_lrc:
                            self.lyric_cache[cache_key] = ("Apple Music", final_lrc)
                            print(f"[Lyrics DEBUG] 来源: Apple Music | song_id={song_id}, sf={sf}, type={ltype}, lang={target_sf}, atmos={use_atmos}, offset={offset_sec}, via={via}, len={len(final_lrc)}")
                            return final_lrc
                        else:
                            print(f"[Lyrics DEBUG] Apple TTML 解析结果为空 | sf={sf}, type={ltype}, via={via}")

                except Exception as e:
                    print(f"[Lyrics DEBUG] 处理 Apple 歌词异常 | sf={sf}, type={ltype}, err={e}")
                    continue

        print(f"[Lyrics DEBUG] Apple Music 歌词获取失败 (song_id={song_id})，准备回退网易云兜底")
        if not title:
            try:
                song_data = await self.get_song_detail(song_id)
                attr = song_data.get("attributes", {})
                title = attr.get("name", "")
                artist = artist or attr.get("artistName", "")
            except Exception as e:
                print(f"[Lyrics DEBUG] 补全歌曲名用于网易云兜底失败: {e}")

        if title:
            fallback_lrc = await self.netease.search_and_get_lyrics(title, artist)
            if fallback_lrc:
                self.lyric_cache[cache_key] = ("Netease", fallback_lrc)
                return fallback_lrc

        print(f"[Lyrics DEBUG] Apple Music 与网易云均未获取到歌词 | song_id={song_id}, title='{title}', artist='{artist}'")
        return ""

    def _parse_time_seconds(self, time_str: str) -> Optional[float]:
        cleaned = time_str.strip().rstrip("s")
        try:
            if ":" in cleaned:
                parts = cleaned.split(":")
                if len(parts) >= 2:
                    s = float(parts[-1])
                    m = float(parts[-2])
                    if len(parts) > 2:
                        m += float(parts[-3]) * 60.0
                    return m * 60.0 + s
                return None
            return float(cleaned)
        except Exception:
            return None

    def _format_time_parts(self, secs: float):
        total_cs = int(max(secs, 0.0) * 100.0 + 0.5)
        m = total_cs // 6000
        rem = total_cs % 6000
        return m, rem // 100, rem % 100

    def _format_line_time(self, secs: float) -> str:
        m, s, cs = self._format_time_parts(secs)
        return f"[{m:02d}:{s:02d}.{cs:02d}]"

    def _format_word_time(self, secs: float) -> str:
        m, s, cs = self._format_time_parts(secs)
        return f"<{m:02d}:{s:02d}.{cs:02d}>"

    def _is_cjk(self, c: str) -> bool:
        return (
            '\u4e00' <= c <= '\u9fff'
            or '\u3400' <= c <= '\u4dbf'
            or '\u3040' <= c <= '\u30ff'
            or '\uac00' <= c <= '\ud7af'
        )

    def _clamp_line_tokens_end(self, tokens: list, next_line_start: Optional[float]) -> float:
        if not tokens:
            return 0.0
        if next_line_start is not None:
            ns = next_line_start
            max_end = max([0.0] + [t["end"] for t in tokens])
            lex_starts = [t["start"] for t in tokens if t["start"] < ns - 0.04 and self._has_lexical_content(t["text"])]
            if lex_starts:
                last_start = max(lex_starts)
            else:
                any_starts = [t["start"] for t in tokens if t["start"] < ns - 0.04]
                last_start = max(any_starts) if any_starts else None
            if last_start is not None:
                avail = ns - last_start
                margin = max(0.03, min(0.08, avail * 0.12))
                min_keep = max(0.04, min(0.12, avail * 0.50))
                cap = min(ns - 0.03, max(last_start + min_keep, ns - margin))
                if max_end > cap:
                    for tok in tokens:
                        if tok["start"] < cap and tok["end"] > cap:
                            tok["end"] = cap
                        elif tok["start"] >= cap and tok["start"] < ns - 0.04 and tok["end"] > ns - 0.04:
                            tok["end"] = ns - 0.04
        return max([0.0] + [t["end"] for t in tokens])

    def _is_phrase_break_punct(self, c: str) -> bool:
        return c in ",，、;；:：!！?？…—。"

    def _is_strong_break_punct(self, c: str) -> bool:
        return c in "。!！?？;；…—"

    def _is_sustain_punct(self, c: str) -> bool:
        return c in "…—~～!！?？"

    def _phrase_break_strength(self, sep: str) -> float:
        if not sep:
            return 0.0
        if any(self._is_strong_break_punct(c) for c in sep):
            return 1.0
        if any(c in ",，:：" for c in sep):
            return 0.65
        if "、" in sep:
            return 0.40
        if "\u3000" in sep or sum(1 for c in sep if c.isspace()) >= 2:
            return 0.60
        return 0.35

    def _is_open_punct(self, c: str) -> bool:
        return c in "(（[【《「『“‘‹«"

    def _is_trail_punct(self, c: str) -> bool:
        return c in ")）]】》」』”’›»,，.。、;；:：!！?？…—~～"

    def _is_small_kana(self, c: str) -> bool:
        return c in "ぁぃぅぇぉっゃゅょゎァィゥェォッャュョヮー"

    def _is_kana(self, c: str) -> bool:
        return '\u3040' <= c <= '\u30ff'

    def _is_non_cjk_vowel(self, c: str) -> bool:
        return c in "aeiouyáàâäãåāéèêëēíìîïīóòôöõøōúùûüūýÿæœаеёиоуыэюя"

    def _has_lexical_content(self, text: str) -> bool:
        return any(c.isalnum() or self._is_cjk(c) for c in text)

    def _sanitize_orig_tokens(self, orig_tokens: list) -> list:
        valid = []
        fallback = []
        for tok in orig_tokens:
            if not tok["text"].strip() or tok["end"] < tok["start"]:
                continue
            cloned = dict(tok)
            fallback.append(cloned)
            if self._has_lexical_content(cloned["text"]):
                valid.append(dict(cloned))
            elif valid:
                prev = valid[-1]
                if prev["is_bg"] == cloned["is_bg"]:
                    if cloned["has_space_after"] or any(c.isspace() for c in cloned["text"]):
                        prev["has_space_after"] = True
                    if cloned["has_break_punct_after"] or any(self._is_phrase_break_punct(c) or c == "." for c in cloned["text"]):
                        prev["has_break_punct_after"] = True
        return fallback if not valid else valid

    def _is_cjk_light_particle(self, c: str) -> bool:
        return c in "的地得了着过過们們之于於与與和或而"

    def _is_cjk_enclitic(self, c: str) -> bool:
        return c in "的地得了着过過们們吧呢吗嗎啊呀啦嘛呐吶呗唄罢罷"

    def _is_cjk_modal_particle(self, c: str) -> bool:
        return c in "啊呀哦噢喔哇呢吧嘛啦呐吶耶哈哼呜嗚哟喲哎唉"

    def _is_cjk_clause_starter(self, c: str) -> bool:
        return c in "我你您他她它这這那但可却卻就也还還又而因所如若当當在把被给給让讓向从從已正只都再别別不没沒总總像想要会會能愿願"

    def _is_en_function_word(self, word: str) -> bool:
        start = 0
        end = len(word)
        while start < end and not ((word[start].isascii() and word[start].isalpha()) or word[start] == "'"):
            start += 1
        while end > start and not ((word[end - 1].isascii() and word[end - 1].isalpha()) or word[end - 1] == "'"):
            end -= 1
        lower = word[start:end].lower()
        return lower in {
            "a", "an", "the", "to", "of", "in", "on", "at", "for", "by", "with",
            "and", "or", "but", "is", "am", "are", "was", "were", "be", "been",
            "it", "its", "as", "so", "if", "my", "your", "his", "her", "our",
            "their", "that", "this", "from", "into", "than", "then", "do", "does", "did"
        }

    def _collapse_ascii_runs(self, s: str) -> str:
        out = []
        prev = ""
        for c in s:
            if c.isascii() and c.isalpha():
                lc = c.lower()
                if lc != prev:
                    out.append(lc)
                    prev = lc
        return "".join(out)

    def _vocalization_class(self, text: str) -> Optional[int]:
        start = 0
        end = len(text)
        while start < end and not (text[start].isalnum() or self._is_cjk(text[start])):
            start += 1
        while end > start and not (text[end - 1].isalnum() or self._is_cjk(text[end - 1])):
            end -= 1
        trimmed = text[start:end]
        if not trimmed:
            return None
        if len(trimmed) == 1:
            c = trimmed[0]
            if c in "哦噢喔哇":
                return 1
            if c in "啊哈":
                return 2
            if c == "耶":
                return 3
            if c in "嘿喂":
                return 4
            if c == "嗯":
                return 5
            if c in "啦呐吶哒噠":
                return 6
            if c in "呜嗚":
                return 7
            return None
        if not trimmed.isascii():
            return None
        raw_lower = trimmed.lower()
        collapsed = self._collapse_ascii_runs(raw_lower)
        if collapsed in ("oh", "woah", "whoa", "wo") or (collapsed == "o" and len(raw_lower) >= 2):
            return 1
        if collapsed in ("ah", "ha", "hah") or (collapsed == "a" and len(raw_lower) >= 2):
            return 2
        if collapsed in ("yeah", "yea", "ya", "ye"):
            return 3
        if collapsed in ("hey", "ay", "eh"):
            return 4
        if collapsed in ("m", "hm", "uh", "um"):
            return 5
        if collapsed in ("la", "na", "da"):
            return 6
        if collapsed in ("wu", "hu"):
            return 7
        return None

    def _normalize_anchor_key(self, text: str) -> str:
        key = "".join(c.lower() for c in text if c.isascii() and c.isalnum())
        if len(key) < 2 or self._is_en_function_word(key):
            return ""
        return key

    def _lexical_pair_match(self, unit_body: str, tok_text: str) -> int:
        u_key = self._normalize_anchor_key(unit_body)
        if u_key and u_key == self._normalize_anchor_key(tok_text):
            return 2
        u_voc = self._vocalization_class(unit_body)
        if u_voc is not None and self._vocalization_class(tok_text) == u_voc:
            return 1
        return 0

    def _has_stretched_vowel(self, text: str) -> bool:
        if any(c in "…~～" for c in text):
            return True
        prev = ""
        run = 0
        for c in text:
            if c.isascii() and c.isalpha():
                lc = c.lower()
                if lc == prev:
                    run += 1
                    if run >= 3:
                        return True
                else:
                    prev = lc
                    run = 1
            else:
                prev = ""
                run = 0
        return False

    def _find_tag_close(self, text: str, start: int) -> Optional[int]:
        i = start
        quote = ""
        n = len(text)
        while i < n:
            ch = text[i]
            if quote:
                if ch == quote:
                    quote = ""
            elif ch in ('"', "'"):
                quote = ch
            elif ch == ">":
                return i
            i += 1
        return None

    def _has_ttm_role(self, attrs: str, role: str) -> bool:
        lower = attrs.lower()
        return f'ttm:role="{role}"' in lower or f"ttm:role='{role}'" in lower

    def _has_outer_parens(self, text: str) -> bool:
        trimmed = text.strip()
        if len(trimmed) < 2:
            return False
        open_ch = trimmed[0]
        if open_ch == "(":
            close_ch = ")"
        elif open_ch == "（":
            close_ch = "）"
        else:
            return False
        if trimmed[-1] != close_ch:
            return False
        depth = 0
        for idx, ch in enumerate(trimmed):
            if ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
                if depth == 0:
                    return idx == len(trimmed) - 1
        return False

    def _ensure_bg_parens(self, text: str) -> str:
        trimmed = text.strip()
        if not trimmed or self._has_outer_parens(trimmed):
            return trimmed
        return f"({trimmed})"

    def _insert_cp_in_leading_paren(self, text: str) -> str:
        trimmed = text.lstrip()
        if not trimmed:
            return text
        leading_ws = text[:len(text) - len(trimmed)]
        first = trimmed[0]
        if first in ("(", "（"):
            rest = trimmed[1:].lstrip()
            if rest.startswith("CP：") or rest.startswith("CP:"):
                return text
            return f"{leading_ws}{first}CP：{rest}"
        if trimmed.startswith("CP：") or trimmed.startswith("CP:"):
            return text
        return f"{leading_ws}CP：{trimmed}"

    def _format_bg_cp(self, text: str) -> str:
        return self._insert_cp_in_leading_paren(self._ensure_bg_parens(text))

    def _decode_plain_xml(self, xml: str) -> str:
        stripped = re.sub(r'<[^>]+>', '', xml)
        decoded = html.unescape(stripped)
        return re.sub(r' +', ' ', decoded).strip()

    def _split_role_spans(self, xml: str, role: str):
        n = len(xml)
        i = 0
        main_out = []
        extracted = []
        first_role_before_main = False
        seen_main_text = False
        cursor = 0

        depth = 0
        capture_depth = None
        capture_outer_start = 0
        capture_inner_start = 0

        while i < n:
            if xml[i] == "<":
                if (
                    i + 5 <= n
                    and xml[i + 1:i + 5].lower() == "span"
                    and (i + 5 == n or xml[i + 5].isspace() or xml[i + 5] in (">", "/"))
                ):
                    gt = self._find_tag_close(xml, i + 5)
                    if gt is not None:
                        self_closing = gt > i + 5 and xml[gt - 1] == "/"
                        if not self_closing:
                            depth += 1
                            if capture_depth is None and self._has_ttm_role(xml[i + 5:gt], role):
                                before_chunk = xml[cursor:i]
                                if re.sub(r'<[^>]+>', '', before_chunk).strip():
                                    seen_main_text = True
                                if not extracted and not seen_main_text:
                                    first_role_before_main = True
                                main_out.append(before_chunk)
                                capture_depth = depth
                                capture_outer_start = i
                                capture_inner_start = gt + 1
                        i = gt + 1
                        continue
                elif (
                    i + 6 <= n
                    and xml[i + 1:i + 6].lower() == "/span"
                    and (i + 6 == n or xml[i + 6].isspace() or xml[i + 6] == ">")
                ):
                    gt = self._find_tag_close(xml, i + 6)
                    if gt is not None:
                        if capture_depth is not None and depth == capture_depth:
                            extracted.append(xml[capture_inner_start:i])
                            cursor = gt + 1
                            capture_depth = None
                        if depth > 0:
                            depth -= 1
                        i = gt + 1
                        continue
            i += 1

        if capture_depth is not None:
            main_out.append(xml[capture_outer_start:])
        elif cursor < n:
            main_out.append(xml[cursor:])

        return "".join(main_out), extracted, first_role_before_main

    def _split_paren_bg(self, text: str, bg_first: bool):
        trimmed = text.strip()
        if len(trimmed) < 3:
            return None
        if not bg_first:
            last = trimmed[-1]
            if last == ")":
                open_ch = "("
            elif last == "）":
                open_ch = "（"
            else:
                return None
            depth = 0
            open_idx = None
            for idx in range(len(trimmed) - 1, -1, -1):
                ch = trimmed[idx]
                if ch == last:
                    depth += 1
                elif ch == open_ch:
                    depth -= 1
                    if depth == 0:
                        open_idx = idx
                        break
            if open_idx is None or open_idx == 0 or open_idx + 2 > len(trimmed) - 1:
                return None
            main_part = trimmed[:open_idx].strip()
            bg_part = trimmed[open_idx:].strip()
            if main_part and bg_part:
                return main_part, bg_part
        else:
            first = trimmed[0]
            if first == "(":
                close_ch = ")"
            elif first == "（":
                close_ch = "）"
            else:
                return None
            depth = 0
            close_idx = None
            for idx, ch in enumerate(trimmed):
                if ch == first:
                    depth += 1
                elif ch == close_ch:
                    depth -= 1
                    if depth == 0:
                        close_idx = idx
                        break
            if close_idx is None or close_idx <= 1 or close_idx + 1 >= len(trimmed):
                return None
            bg_part = trimmed[:close_idx + 1].strip()
            main_part = trimmed[close_idx + 1:].strip()
            if main_part and bg_part:
                return main_part, bg_part
        return None

    def _extract_ttml_line(self, xml_content: str, mark_bg_prefix: bool = False, offset_sec: float = 0.0, next_line_start: Optional[float] = None):
        if not xml_content:
            return "", []

        n = len(xml_content)
        i = 0
        stack = []
        leaf_spans = []
        bg_group_counter = 0

        while i < n:
            if xml_content[i] == "<":
                if (
                    i + 5 <= n
                    and xml_content[i + 1:i + 5].lower() == "span"
                    and (i + 5 == n or xml_content[i + 5].isspace() or xml_content[i + 5] in (">", "/"))
                ):
                    gt = self._find_tag_close(xml_content, i + 5)
                    if gt is not None:
                        self_closing = gt > i + 5 and xml_content[gt - 1] == "/"
                        if not self_closing:
                            attrs = xml_content[i + 5:gt]
                            b_match = re.search(r'(?i)begin="([^"]+)"', attrs)
                            e_match = re.search(r'(?i)end="([^"]+)"', attrs)
                            b_sec = self._parse_time_seconds(b_match.group(1)) if b_match else None
                            e_sec = self._parse_time_seconds(e_match.group(1)) if e_match else None
                            begin = max(b_sec + offset_sec, 0.0) if b_sec is not None else None
                            end = max(e_sec + offset_sec, 0.0) if e_sec is not None else None
                            parent_bg_group = stack[-1]["bg_group"] if stack else 0
                            is_this_bg = self._has_ttm_role(attrs, "x-bg")
                            if is_this_bg and parent_bg_group == 0:
                                bg_group_counter += 1
                                bg_group = bg_group_counter
                            else:
                                bg_group = parent_bg_group
                            stack.append({
                                "tag_start": i,
                                "content_start": gt + 1,
                                "begin": begin,
                                "end": end,
                                "has_timed_child": False,
                                "is_bg": bg_group > 0,
                                "bg_group": bg_group
                            })
                        i = gt + 1
                        continue
                elif (
                    i + 6 <= n
                    and xml_content[i + 1:i + 6].lower() == "/span"
                    and (i + 6 == n or xml_content[i + 6].isspace() or xml_content[i + 6] == ">")
                ):
                    gt = self._find_tag_close(xml_content, i + 6)
                    if gt is not None:
                        if stack:
                            frame = stack.pop()
                            if frame["begin"] is not None and frame["end"] is not None:
                                if not frame["has_timed_child"]:
                                    if stack:
                                        stack[-1]["has_timed_child"] = True
                                    leaf_spans.append({
                                        "start": frame["tag_start"],
                                        "end": gt + 1,
                                        "inner_start": frame["content_start"],
                                        "inner_end": i,
                                        "begin_sec": frame["begin"],
                                        "end_sec": frame["end"],
                                        "is_bg": frame["is_bg"],
                                        "bg_group": frame["bg_group"]
                                    })
                                elif stack:
                                    stack[-1]["has_timed_child"] = True
                            elif frame["has_timed_child"] and stack:
                                stack[-1]["has_timed_child"] = True
                        i = gt + 1
                        continue
            i += 1

        if not leaf_spans:
            if mark_bg_prefix:
                main_xml, bg_xmls, bg_first = self._split_role_spans(xml_content, "x-bg")
                if bg_xmls:
                    main_plain = self._decode_plain_xml(main_xml)
                    bg_parts = [
                        self._format_bg_cp(s)
                        for s in (self._decode_plain_xml(b) for b in bg_xmls)
                        if s
                    ]
                    bg_plain = " ".join(bg_parts)
                    if not main_plain:
                        combined = bg_plain
                    elif not bg_plain:
                        combined = main_plain
                    elif bg_first:
                        combined = f"{bg_plain} {main_plain}"
                    else:
                        combined = f"{main_plain} {bg_plain}"
                    return combined, []
            return self._decode_plain_xml(xml_content), []

        leaf_spans.sort(key=lambda s: s["start"])

        bg_bounds = {}
        if mark_bg_prefix:
            for idx, span in enumerate(leaf_spans):
                if span["is_bg"]:
                    inner_plain = re.sub(r'<[^>]+>', '', xml_content[span["inner_start"]:span["inner_end"]])
                    inner_decoded = html.unescape(inner_plain)
                    if inner_decoded.strip():
                        grp = span["bg_group"]
                        if grp in bg_bounds:
                            bg_bounds[grp][1] = idx
                        else:
                            bg_bounds[grp] = [idx, idx]

        out = ""
        tokens = []
        cursor = 0

        for idx, span in enumerate(leaf_spans):
            if span["start"] > cursor:
                gap_plain = re.sub(r'<[^>]+>', '', xml_content[cursor:span["start"]])
                gap_decoded = html.unescape(gap_plain)
                if tokens:
                    if any(c.isspace() for c in gap_decoded):
                        tokens[-1]["has_space_after"] = True
                    if any(self._is_phrase_break_punct(c) or c == "." for c in gap_decoded):
                        tokens[-1]["has_break_punct_after"] = True
                out += gap_decoded

            inner_plain = re.sub(r'<[^>]+>', '', xml_content[span["inner_start"]:span["inner_end"]])
            inner_decoded = html.unescape(inner_plain)
            if tokens and inner_decoded and inner_decoded[0].isspace():
                tokens[-1]["has_space_after"] = True

            display_text = inner_decoded
            if mark_bg_prefix and span["is_bg"]:
                bounds = bg_bounds.get(span["bg_group"])
                if bounds:
                    first_idx, last_idx = bounds
                    if idx == first_idx:
                        if out.endswith("("):
                            out = out[:-1]
                            display_text = self._insert_cp_in_leading_paren("(" + display_text.lstrip())
                        elif out.endswith("（"):
                            out = out[:-1]
                            display_text = self._insert_cp_in_leading_paren("（" + display_text.lstrip())
                        elif out.rstrip().endswith("(") or out.rstrip().endswith("（"):
                            display_text = self._insert_cp_in_leading_paren(display_text)
                        elif display_text.lstrip().startswith("(") or display_text.lstrip().startswith("（"):
                            display_text = self._insert_cp_in_leading_paren(display_text)
                        else:
                            trimmed = display_text.lstrip()
                            lead_len = len(display_text) - len(trimmed)
                            prefixed = self._insert_cp_in_leading_paren(trimmed)
                            display_text = f"{display_text[:lead_len]}({prefixed}"
                    if idx == last_idx:
                        close_in_self = display_text.rstrip().endswith(")") or display_text.rstrip().endswith("）")
                        next_slice_end = leaf_spans[idx + 1]["start"] if idx + 1 < len(leaf_spans) else n
                        after_plain = re.sub(r'<[^>]+>', '', xml_content[span["end"]:next_slice_end])
                        after_decoded = html.unescape(after_plain)
                        close_in_after = after_decoded.lstrip().startswith(")") or after_decoded.lstrip().startswith("）")
                        if not close_in_self and not close_in_after:
                            trimmed_end = display_text.rstrip()
                            trail = display_text[len(trimmed_end):]
                            display_text = f"{trimmed_end}){trail}"

            out += self._format_word_time(span["begin_sec"])
            out += display_text
            has_space_after = bool(inner_decoded) and inner_decoded[-1].isspace()
            trimmed_inner = inner_decoded.rstrip()
            has_break_punct_after = bool(trimmed_inner) and (self._is_phrase_break_punct(trimmed_inner[-1]) or trimmed_inner[-1] == ".")
            tokens.append({
                "start": span["begin_sec"],
                "end": span["end_sec"],
                "text": inner_decoded,
                "is_bg": span["is_bg"],
                "has_space_after": has_space_after,
                "has_break_punct_after": has_break_punct_after
            })
            cursor = span["end"]

        if cursor < n:
            tail_plain = re.sub(r'<[^>]+>', '', xml_content[cursor:])
            tail_decoded = html.unescape(tail_plain)
            if tokens:
                if any(c.isspace() for c in tail_decoded):
                    tokens[-1]["has_space_after"] = True
                if any(self._is_phrase_break_punct(c) or c == "." for c in tail_decoded):
                    tokens[-1]["has_break_punct_after"] = True
            out += tail_decoded

        collapsed = re.sub(r' +', ' ', out).strip()
        if tokens:
            max_end_sec = self._clamp_line_tokens_end(tokens, next_line_start)
            final_text = f"{collapsed}{self._format_word_time(max_end_sec)}"
        else:
            final_text = collapsed
        return final_text, tokens

    def _split_translation_phrases(self, text: str):
        has_cjk = any(self._is_cjk(c) for c in text)
        phrases = []
        body = ""
        i = 0
        n = len(text)

        while i < n:
            c = text[i]
            is_cjk_space_break = False
            if has_cjk and c.isspace():
                if c == "\u3000":
                    is_cjk_space_break = True
                else:
                    sp_end = i
                    while sp_end < n and text[sp_end].isspace():
                        sp_end += 1
                    sp_len = sp_end - i
                    prev_non_ws = next((ch for ch in reversed(body) if not ch.isspace()), "")
                    prev_cjk = self._is_cjk(prev_non_ws) if prev_non_ws else False
                    next_cjk = self._is_cjk(text[sp_end]) if sp_end < n else False
                    is_cjk_space_break = sp_len >= 2 or (prev_cjk and next_cjk)

            if self._is_phrase_break_punct(c) or is_cjk_space_break:
                sep = ""
                while i < n and (self._is_phrase_break_punct(text[i]) or text[i].isspace()):
                    sep += text[i]
                    i += 1
                if body.strip():
                    phrases.append([body, sep])
                    body = ""
                else:
                    body += sep
            else:
                body += c
                i += 1

        if body:
            if not body.strip() and phrases:
                phrases[-1][1] += body
            else:
                phrases.append([body, ""])

        return phrases

    def _estimate_latin_syllables(self, word: str) -> float:
        syllables = 0
        prev_vowel = False
        letter_count = 0
        digit_count = 0
        last_char = ""
        for c in word:
            if c.isalpha() and not self._is_cjk(c):
                lower_c = c.lower()
                lc = lower_c[0] if lower_c else c
                is_v = self._is_non_cjk_vowel(lc)
                if is_v and not prev_vowel:
                    syllables += 1
                prev_vowel = is_v
                letter_count += 1
                last_char = lc
            elif c.isascii() and c.isdigit():
                digit_count += 1
                prev_vowel = False
            elif c not in ("'", "-", "’"):
                prev_vowel = False
        if last_char == "e" and syllables > 1 and letter_count > 2:
            syllables -= 1
        if syllables == 0 and letter_count > 0:
            syllables = 1
        return float(syllables) + float(digit_count) * 0.85

    def _token_weight(self, text: str) -> float:
        cjk_w = 0.0
        cjk_count = 0
        alnum_count = 0
        for c in text:
            if self._is_cjk(c):
                cjk_count += 1
                if self._is_small_kana(c):
                    cjk_w += 0.38
                elif self._is_kana(c) or self._is_cjk_light_particle(c):
                    cjk_w += 0.72
                else:
                    cjk_w += 1.0
            elif c.isalnum():
                alnum_count += 1
        if alnum_count > 0:
            syl = self._estimate_latin_syllables(text)
            root_w = max(math.sqrt(alnum_count), 1.0)
            base = (0.65 * syl + 0.35 * root_w) if syl > 0.0 else root_w
            latin_w = base * 0.72 if self._is_en_function_word(text) else base
        else:
            latin_w = 0.0
        if cjk_count > 0:
            return cjk_w + latin_w
        if latin_w > 0.0:
            return latin_w
        return 1.0

    def _tokenize_translation_units(self, text: str) -> list:
        units = []
        prefix = ""
        prev_ended_with_boundary = False
        i = 0
        n = len(text)

        while i < n:
            c = text[i]
            if self._is_open_punct(c):
                prefix += c
                i += 1
            elif self._is_cjk(c):
                unit = prefix + c
                prefix = ""
                i += 1
                trail = ""
                while i < n and (self._is_trail_punct(text[i]) or text[i].isspace()):
                    unit += text[i]
                    trail += text[i]
                    i += 1
                has_more_lexical = any(ch.isalnum() or self._is_cjk(ch) for ch in text[i:])
                has_sustain = any(self._is_sustain_punct(ch) for ch in trail)
                has_strong_break = has_more_lexical and any(self._is_strong_break_punct(ch) for ch in trail)
                has_any_break = has_more_lexical and any(self._is_phrase_break_punct(ch) for ch in trail)
                if self._is_small_kana(c) and not has_any_break:
                    w = 0.38
                elif (self._is_kana(c) or self._is_cjk_light_particle(c)) and not has_any_break:
                    w = 0.72
                else:
                    w = 1.0
                if has_strong_break:
                    w += 0.35
                elif has_any_break:
                    w += 0.20
                affinity = 1.0 if prev_ended_with_boundary else 0.0
                if self._is_small_kana(c):
                    affinity -= 0.95
                elif self._is_cjk_enclitic(c):
                    affinity -= 0.85
                elif self._is_cjk_clause_starter(c):
                    affinity += 0.45
                body = c
                is_interj = self._vocalization_class(body) is not None
                prev_ended_with_boundary = any(ch.isspace() or self._is_trail_punct(ch) for ch in trail)
                units.append({
                    "text": unit,
                    "body": body,
                    "weight": w,
                    "break_before_affinity": affinity,
                    "has_sustain_punct": has_sustain,
                    "is_modal_tail": self._is_cjk_modal_particle(c),
                    "is_interjection": is_interj
                })
            elif (
                c.isalnum()
                or c in ("'", "-")
                or (c == "’" and i + 1 < n and text[i + 1].isalpha() and not self._is_cjk(text[i + 1]))
            ):
                unit = prefix
                prefix = ""
                word_body = ""
                while i < n and (
                    (not self._is_cjk(text[i]) and text[i].isalnum())
                    or text[i] in ("'", "-")
                    or (text[i] == "’" and i + 1 < n and text[i + 1].isalpha() and not self._is_cjk(text[i + 1]))
                ):
                    unit += text[i]
                    word_body += text[i]
                    i += 1
                trail = ""
                while i < n and (self._is_trail_punct(text[i]) or text[i].isspace()):
                    unit += text[i]
                    trail += text[i]
                    i += 1
                has_more_lexical = any(ch.isalnum() or self._is_cjk(ch) for ch in text[i:])
                has_sustain = any(self._is_sustain_punct(ch) for ch in trail) or self._has_stretched_vowel(word_body)
                has_strong_break = has_more_lexical and any(self._is_strong_break_punct(ch) for ch in trail)
                has_any_break = has_more_lexical and any(self._is_phrase_break_punct(ch) for ch in trail)
                w = self._token_weight(word_body)
                if has_strong_break:
                    w += 0.35
                elif has_any_break:
                    w += 0.20
                affinity = 0.90 if prev_ended_with_boundary else 0.0
                is_interj = self._vocalization_class(word_body) is not None
                prev_ended_with_boundary = any(ch.isspace() or self._is_trail_punct(ch) for ch in trail)
                units.append({
                    "text": unit,
                    "body": word_body,
                    "weight": w,
                    "break_before_affinity": affinity,
                    "has_sustain_punct": has_sustain,
                    "is_modal_tail": is_interj,
                    "is_interjection": is_interj
                })
            else:
                if units:
                    units[-1]["text"] += c
                    if self._is_sustain_punct(c):
                        units[-1]["has_sustain_punct"] = True
                else:
                    prefix += c
                i += 1

        if prefix:
            if units:
                units[-1]["text"] += prefix
            else:
                units.append({
                    "text": prefix,
                    "body": "",
                    "weight": 1.0,
                    "break_before_affinity": 0.0,
                    "has_sustain_punct": False,
                    "is_modal_tail": False,
                    "is_interjection": False
                })

        if len(units) >= 2:
            first = units[0]
            if first["is_interjection"] and any(self._is_phrase_break_punct(ch) or ch.isspace() for ch in first["text"]):
                first["weight"] *= 1.15
            last = units[-1]
            if last["is_modal_tail"]:
                last["weight"] = max(last["weight"] * 1.28, 1.15)
            elif len(last["body"]) == 1 and self._is_cjk_light_particle(last["body"][0]):
                last["weight"] = max(last["weight"], 0.90)
            if last["has_sustain_punct"]:
                last["weight"] *= 1.18

        return units

    def _is_intra_latin_join(self, cur: dict, nxt: dict) -> bool:
        if cur["has_space_after"] or cur["has_break_punct_after"]:
            return False
        if (nxt["start"] - cur["end"]) >= 0.15:
            return False
        if any(self._is_cjk(c) for c in cur["text"]) or any(self._is_cjk(c) for c in nxt["text"]):
            return False
        return any(c.isalnum() for c in cur["text"]) and any(c.isalnum() for c in nxt["text"])

    def _soft_melisma_dur(self, dur: float) -> float:
        d = max(dur, 0.02)
        if d <= 0.85:
            return d ** 0.55
        return (0.85 ** 0.55) + math.log(1.0 + (d - 0.85)) * 0.28

    def _compute_token_weights(self, tokens: list) -> list:
        n = len(tokens)
        if n == 0:
            return []

        text_weights = [0.0] * n
        i = 0
        while i < n:
            j = i + 1
            while j < n and self._is_intra_latin_join(tokens[j - 1], tokens[j]):
                j += 1
            if j == i + 1:
                text_weights[i] = self._token_weight(tokens[i]["text"])
            else:
                combined = "".join(tok["text"].strip() for tok in tokens[i:j])
                group_durs = [max(self._soft_melisma_dur(tok["end"] - tok["start"]), 0.04) for tok in tokens[i:j]]
                word_w = self._token_weight(combined)
                sum_d = max(sum(group_durs), 1e-9)
                for offset, d in enumerate(group_durs):
                    text_weights[i + offset] = word_w * (d / sum_d)
            i = j

        damped_durs = []
        for t in tokens:
            base = self._soft_melisma_dur(t["end"] - t["start"])
            damped_durs.append(base * 0.92 if self._has_stretched_vowel(t["text"]) else base)

        sum_tw = max(sum(text_weights), 1e-9)
        sum_dd = max(sum(damped_durs), 1e-9)

        return [
            max(0.46 * (text_weights[idx] / sum_tw) + 0.54 * (damped_durs[idx] / sum_dd), 1e-6)
            for idx in range(n)
        ]

    def _boundary_split_score(self, tokens: list, idx: int, sep_strength: float) -> float:
        cur = tokens[idx]
        nxt = tokens[idx + 1]
        if self._is_intra_latin_join(cur, nxt):
            return -1.5
        gap = max(nxt["start"] - cur["end"], 0.0)
        if cur["has_break_punct_after"]:
            trimmed_cur = cur["text"].rstrip()
            strong = bool(trimmed_cur) and self._is_strong_break_punct(trimmed_cur[-1])
            punct_str = 0.14 if strong else 0.09
        else:
            punct_str = 0.0
        gap_str = min((gap - 0.04) * 0.30, 0.18) if gap >= 0.06 else 0.0
        orig_strength = min(punct_str + gap_str, 0.24)
        bonus = orig_strength * (0.55 + 0.45 * sep_strength)
        if sep_strength >= 0.85 and (gap >= 0.22 or punct_str >= 0.14):
            bonus += 0.04
        elif sep_strength >= 0.85 and gap < 0.03 and not cur["has_break_punct_after"]:
            bonus -= 0.04
        return bonus

    def _dp_split_phrases(self, phrases: list, tokens: list, weights: list):
        m = len(phrases)
        n = len(tokens)
        if m <= 1 or n < m or n > 128:
            return None

        phrase_weights = []
        phrase_first_bodies = []
        phrase_last_bodies = []
        for b, s in phrases:
            units = self._tokenize_translation_units(b)
            if any(self._is_sustain_punct(c) for c in s):
                has_multi = len(units) >= 2
                if units and not units[-1]["has_sustain_punct"]:
                    units[-1]["has_sustain_punct"] = True
                    if has_multi:
                        units[-1]["weight"] *= 1.18
            phrase_weights.append(max(sum(u["weight"] for u in units), 1.0))
            phrase_first_bodies.append(units[0]["body"] if units else "")
            phrase_last_bodies.append(units[-1]["body"] if units else "")

        sep_strengths = [self._phrase_break_strength(s) for _, s in phrases]
        total_pw = max(sum(phrase_weights), 1e-9)
        phrase_frac = []
        prefix_pf = [0.0]
        acc_p = 0.0
        for w in phrase_weights:
            f = w / total_pw
            phrase_frac.append(f)
            acc_p += f
            prefix_pf.append(acc_p)

        total_tw = max(sum(weights), 1e-9)
        prefix_tw = [0.0]
        acc_t = 0.0
        for w in weights:
            acc_t += w / total_tw
            prefix_tw.append(acc_t)

        inf = math.inf
        dp = [[inf] * (n + 1) for _ in range(m + 1)]
        parent = [[0] * (n + 1) for _ in range(m + 1)]
        dp[0][0] = 0.0

        for seg in range(1, m + 1):
            min_end = seg
            max_end = n - (m - seg)
            target_seg_f = phrase_frac[seg - 1]
            target_cum_f = prefix_pf[seg]
            seg_sep_str = sep_strengths[seg - 1]
            for end in range(min_end, max_end + 1):
                min_prev = seg - 1
                max_prev = end - 1
                split_term = -self._boundary_split_score(tokens, end - 1, seg_sep_str) if seg < m else 0.0
                cum_err = ((prefix_tw[end] - target_cum_f) ** 2) * 2.5
                end_lex_kind = self._lexical_pair_match(phrase_last_bodies[seg - 1], tokens[end - 1]["text"])
                end_lex = 0.10 if end_lex_kind == 2 else (0.06 if end_lex_kind == 1 else 0.0)
                for prev in range(min_prev, max_prev + 1):
                    prev_cost = dp[seg - 1][prev]
                    if not math.isfinite(prev_cost):
                        continue
                    start_lex_kind = self._lexical_pair_match(phrase_first_bodies[seg - 1], tokens[prev]["text"])
                    start_lex = 0.10 if start_lex_kind == 2 else (0.06 if start_lex_kind == 1 else 0.0)
                    seg_f = max(prefix_tw[end] - prefix_tw[prev], 1e-4)
                    seg_err = ((seg_f - target_seg_f) ** 2) * 4.5
                    ratio_err = (math.log(seg_f / max(target_seg_f, 1e-4)) ** 2) * 0.12
                    cost = prev_cost + seg_err + cum_err + ratio_err + split_term - start_lex - end_lex
                    if cost < dp[seg][end]:
                        dp[seg][end] = cost
                        parent[seg][end] = prev

        if not math.isfinite(dp[m][n]):
            return None

        ends = [0] * m
        cur = n
        for seg in range(m, 0, -1):
            ends[seg - 1] = cur
            cur = parent[seg][cur]
        return ends

    def _find_internal_anchors(self, units: list, chunk: list, chunk_weights: list) -> list:
        u_len = len(units)
        k_len = len(chunk)
        if u_len < 2 or k_len < 2:
            return []

        total_u = max(sum(u["weight"] for u in units), 1e-9)
        unit_pref = [0.0]
        acc_u = 0.0
        for u in units:
            acc_u += u["weight"]
            unit_pref.append(acc_u / total_u)

        total_w = max(sum(chunk_weights), 1e-9)
        tok_pref = [0.0]
        acc_w = 0.0
        for w in chunk_weights:
            acc_w += w
            tok_pref.append(acc_w / total_w)

        candidates = []

        head_match = self._lexical_pair_match(units[0]["body"], chunk[0]["text"])
        if head_match > 0:
            head_gap = max(chunk[1]["start"] - chunk[0]["end"], 0.0)
            candidates.append({
                "unit_idx": 1,
                "tok_idx": 1,
                "is_pause_boundary": head_gap >= 0.12 or chunk[0]["has_break_punct_after"],
                "priority": 4 if head_match == 2 else 3,
                "cost": abs(unit_pref[1] - tok_pref[1])
            })

        tail_match = self._lexical_pair_match(units[u_len - 1]["body"], chunk[k_len - 1]["text"])
        if tail_match > 0:
            tail_gap = max(chunk[k_len - 1]["start"] - chunk[k_len - 2]["end"], 0.0)
            candidates.append({
                "unit_idx": u_len - 1,
                "tok_idx": k_len - 1,
                "is_pause_boundary": tail_gap >= 0.12 or chunk[k_len - 2]["has_break_punct_after"],
                "priority": 4 if tail_match == 2 else 3,
                "cost": abs(unit_pref[u_len - 1] - tok_pref[k_len - 1])
            })

        for k in range(k_len - 1):
            if self._is_intra_latin_join(chunk[k], chunk[k + 1]):
                continue
            gap = chunk[k + 1]["start"] - chunk[k]["end"]
            is_punct_pause = gap >= 0.14 and chunk[k]["has_break_punct_after"]
            is_pause = gap >= 0.26 or is_punct_pause
            if not is_pause:
                continue
            p_gap = tok_pref[k + 1]
            best_u = None
            for u_idx in range(1, u_len):
                if units[u_idx]["break_before_affinity"] < -0.2 and gap < 0.45:
                    continue
                dist = abs(unit_pref[u_idx] - p_gap)
                u_frac = units[u_idx]["weight"] / total_u
                radius = min(max(u_frac * 0.55, 0.05), 0.13)
                if dist <= radius:
                    score = dist - units[u_idx]["break_before_affinity"] * 0.035
                    if best_u is None or score < best_u[1]:
                        best_u = (u_idx, score)
            if best_u is not None:
                candidates.append({
                    "unit_idx": best_u[0],
                    "tok_idx": k + 1,
                    "is_pause_boundary": True,
                    "priority": 2 if is_punct_pause else 1,
                    "cost": best_u[1]
                })

        for u_idx in range(1, u_len):
            best_k = None
            for k in range(1, k_len):
                m_kind = self._lexical_pair_match(units[u_idx]["body"], chunk[k]["text"])
                if m_kind == 0:
                    continue
                dist = abs(unit_pref[u_idx] - tok_pref[k])
                if dist <= 0.25:
                    adjusted = dist if m_kind == 2 else dist + 0.04
                    if best_k is None or adjusted < best_k[2]:
                        best_k = (k, m_kind, adjusted)
            if best_k is not None:
                candidates.append({
                    "unit_idx": u_idx,
                    "tok_idx": best_k[0],
                    "is_pause_boundary": False,
                    "priority": 4 if best_k[1] == 2 else 3,
                    "cost": best_k[2]
                })

        candidates.sort(key=lambda a: (-a["priority"], a["cost"], a["unit_idx"]))

        anchors = []
        for cand in candidates:
            pos = 0
            while pos < len(anchors) and anchors[pos]["unit_idx"] < cand["unit_idx"]:
                pos += 1
            if pos > 0:
                prev_u = anchors[pos - 1]["unit_idx"]
                prev_t = anchors[pos - 1]["tok_idx"]
            else:
                prev_u, prev_t = 0, 0
            if pos < len(anchors):
                next_u = anchors[pos]["unit_idx"]
                next_t = anchors[pos]["tok_idx"]
            else:
                next_u, next_t = u_len, k_len
            if (
                cand["unit_idx"] <= prev_u
                or cand["unit_idx"] >= next_u
                or cand["tok_idx"] <= prev_t
                or cand["tok_idx"] >= next_t
            ):
                continue
            if cand["priority"] <= 2:
                parent_u = max(unit_pref[next_u] - unit_pref[prev_u], 1e-6)
                parent_t = max(tok_pref[next_t] - tok_pref[prev_t], 1e-6)
                parent_ratio = parent_u / parent_t
                left_ratio = max(unit_pref[cand["unit_idx"]] - unit_pref[prev_u], 1e-6) / max(tok_pref[cand["tok_idx"]] - tok_pref[prev_t], 1e-6)
                right_ratio = max(unit_pref[next_u] - unit_pref[cand["unit_idx"]], 1e-6) / max(tok_pref[next_t] - tok_pref[cand["tok_idx"]], 1e-6)
                l_dev = left_ratio / parent_ratio
                r_dev = right_ratio / parent_ratio
                if not (0.45 <= l_dev <= 2.2) or not (0.45 <= r_dev <= 2.2):
                    continue
            anchors.insert(pos, cand)

        return anchors

    def _interpolate_subsegment_times(self, sub_units: list, sub_chunk: list, sub_weights: list, min_start: float, next_pause_after: bool) -> list:
        m = len(sub_units)
        if m == 0 or not sub_chunk:
            return []

        total_w = max(sum(sub_weights), 1e-9)
        curve = []
        acc_w = 0.0
        chunk_len = len(sub_chunk)
        for idx, (tok, w) in enumerate(zip(sub_chunk, sub_weights)):
            ns = acc_w / total_w
            acc_w += w
            ne = acc_w / total_w
            ts = tok["start"]
            te = max(tok["end"], ts)
            if idx + 1 < chunk_len:
                next_ts = sub_chunk[idx + 1]["start"]
                if next_ts >= ts and te > next_ts:
                    te = next_ts
            curve.append((ns, ne, ts, te))

        total_u = max(sum(u["weight"] for u in sub_units), 1e-9)
        last_unit_tail = sub_units[-1]["is_modal_tail"] or sub_units[-1]["has_sustain_punct"]
        first_unit_interj = sub_units[0]["is_interjection"]
        curve_len = len(curve)

        unit_ps = []
        acc_u = 0.0
        for unit in sub_units:
            unit_ps.append(max(0.0, min(1.0, acc_u / total_u)))
            acc_u += unit["weight"]

        last_seg = curve[-1]
        last_dur = max(last_seg[3] - last_seg[2], 0.0)
        if curve_len > 1:
            pre_dur = sum(min(max(te - ts, 0.0), 0.85) for _, _, ts, te in curve[:-1])
            pre_u_w = max(total_u * last_seg[0], 0.5)
            natural_pace = max(0.14, min(0.52, pre_dur / pre_u_w))
        else:
            natural_pace = max(0.14, min(0.55, (last_dur / total_u) * 0.72))

        first_in_last = None
        if last_dur > 0.75:
            for idx, p in enumerate(unit_ps):
                if p >= last_seg[0]:
                    first_in_last = idx
                    break

        if first_in_last is not None:
            offset_w = max(unit_ps[first_in_last] - last_seg[0], 0.0) * total_u
            entry_cap = 0.32 if first_in_last + 1 == m else 0.24
            melisma_entry_t = last_seg[2] + min(offset_w * natural_pace * 1.05, last_dur * entry_cap)
            melisma_pre_w = sum(u["weight"] for u in sub_units[first_in_last:m - 1])
            max_core_frac = 0.58 if (next_pause_after or last_unit_tail or curve_len == 1) else 0.68
            if first_in_last + 1 < m:
                tail_w = max(sub_units[m - 1]["weight"], 0.5)
                lin_span = last_dur * (melisma_pre_w / (melisma_pre_w + tail_w))
                pace_span = melisma_pre_w * natural_pace * 1.15
                target_last = min(melisma_entry_t + min(pace_span, lin_span), last_seg[2] + last_dur * max_core_frac)
            else:
                target_last = melisma_entry_t
            melisma_last_start_t = max(target_last, melisma_entry_t)
        else:
            melisma_entry_t = 0.0
            melisma_last_start_t = 0.0
            melisma_pre_w = 0.0

        raw_times = []
        for u_idx, p in enumerate(unit_ps):
            if first_in_last is not None and u_idx >= first_in_last:
                if u_idx + 1 == m:
                    t = melisma_last_start_t
                else:
                    local_w = sum(u["weight"] for u in sub_units[first_in_last:u_idx])
                    frac = max(0.0, min(1.0, local_w / max(melisma_pre_w, 1e-9)))
                    t = melisma_entry_t + frac * (melisma_last_start_t - melisma_entry_t)
            else:
                val = curve[-1][3]
                for c_idx, (ns, ne, ts, te) in enumerate(curve):
                    if p < ne or c_idx + 1 == curve_len:
                        span = max(ne - ns, 1e-9)
                        ratio = max(0.0, min(1.0, (p - ns) / span))
                        dur = max(te - ts, 0.0)
                        if dur > 0.75:
                            is_first_tok = c_idx == 0
                            tok_gap_after = max(sub_chunk[c_idx + 1]["start"] - te, 0.0) if c_idx + 1 < curve_len else 0.0
                            if is_first_tok and curve_len > 1 and first_unit_interj:
                                gamma = max(1.0 - min((dur - 0.75) * 0.14, 0.22), 0.78)
                            elif tok_gap_after >= 0.15:
                                gamma = min(1.0 + min((dur - 0.75) * 0.22, 0.40), 1.40)
                            else:
                                gamma = min(1.0 + min((dur - 0.75) * 0.10, 0.15), 1.15)
                            curved_ratio = ratio ** gamma
                        else:
                            curved_ratio = ratio
                        val = ts + curved_ratio * dur
                        break
                t = val
            raw_times.append(t)

        if min_start > 0.0 and sub_chunk[0]["start"] <= min_start:
            seg_start = min(min_start + 0.02, max(sub_chunk[-1]["end"], min_start))
        else:
            seg_start = max(sub_chunk[0]["start"], min_start)
        seg_end = max(sub_chunk[-1]["end"], seg_start)
        min_step = min(((seg_end - seg_start) / float(m)) * 0.32, 0.035) if (m > 1 and seg_end > seg_start) else 0.0

        times = []
        for idx, rt in enumerate(raw_times):
            max_allowed = max(seg_end - min_step * float(m - idx), seg_start)
            if idx == 0:
                t = min(max(rt, seg_start), max_allowed)
            else:
                prev = times[idx - 1]
                t = min(max(rt, prev + min_step), max(max_allowed, prev))
            times.append(t)

        return times

    def _map_phrase_to_chunk(self, body: str, trailing_sep: str, chunk: list, chunk_weights: list, next_chunk_start: Optional[float], prepend_cp: bool, last_emitted_t: float, out: list) -> float:
        units = self._tokenize_translation_units(body)
        if not units or not chunk:
            out.append(self._insert_cp_in_leading_paren(body) if prepend_cp else body)
            out.append(trailing_sep)
            return last_emitted_t

        if any(self._is_sustain_punct(c) for c in trailing_sep):
            has_multi = len(units) >= 2
            if not units[-1]["has_sustain_punct"]:
                units[-1]["has_sustain_punct"] = True
                if has_multi:
                    units[-1]["weight"] *= 1.18

        chunk_end = max(chunk[-1]["end"], last_emitted_t)
        has_pause_after = (next_chunk_start - chunk_end >= 0.04) if next_chunk_start is not None else False

        anchors = self._find_internal_anchors(units, chunk, chunk_weights)
        u_start = 0
        t_start = 0
        all_times = []

        for anchor in anchors:
            sub_times = self._interpolate_subsegment_times(
                units[u_start:anchor["unit_idx"]],
                chunk[t_start:anchor["tok_idx"]],
                chunk_weights[t_start:anchor["tok_idx"]],
                last_emitted_t,
                anchor["is_pause_boundary"]
            )
            if sub_times:
                last_emitted_t = sub_times[-1]
            all_times.extend(sub_times)
            u_start = anchor["unit_idx"]
            t_start = anchor["tok_idx"]

        tail_times = self._interpolate_subsegment_times(
            units[u_start:],
            chunk[t_start:],
            chunk_weights[t_start:],
            last_emitted_t,
            has_pause_after
        )
        if tail_times:
            last_emitted_t = tail_times[-1]
        all_times.extend(tail_times)

        for u_idx, (unit, t) in enumerate(zip(units, all_times)):
            out.append(self._format_word_time(t))
            if prepend_cp and u_idx == 0:
                out.append(self._insert_cp_in_leading_paren(unit["text"]))
            else:
                out.append(unit["text"])

        if trailing_sep:
            if has_pause_after:
                sep_t = max(chunk_end, last_emitted_t)
                last_emitted_t = sep_t
                out.append(self._format_word_time(sep_t))
                out.append(trailing_sep)
            else:
                out.append(trailing_sep)

        return last_emitted_t

    def _align_plain_to_tokens(self, trans_text: str, valid_tokens: list, prepend_cp: bool, emit_final_end: bool) -> str:
        trimmed_trans = trans_text.strip()
        if not trimmed_trans:
            return ""

        clean_tokens = self._sanitize_orig_tokens(valid_tokens)
        if not clean_tokens:
            return self._format_bg_cp(trimmed_trans) if prepend_cp else trimmed_trans

        prepared = self._ensure_bg_parens(trimmed_trans) if prepend_cp else trimmed_trans
        weights = self._compute_token_weights(clean_tokens)
        phrases = self._split_translation_phrases(prepared)
        out = []
        last_emitted_t = 0.0

        ends = self._dp_split_phrases(phrases, clean_tokens, weights)
        if ends is not None:
            start_idx = 0
            for seg_idx, (body, sep) in enumerate(phrases):
                end_idx = ends[seg_idx]
                chunk = clean_tokens[start_idx:end_idx]
                chunk_w = weights[start_idx:end_idx]
                next_start = clean_tokens[end_idx]["start"] if end_idx < len(clean_tokens) else None
                last_emitted_t = self._map_phrase_to_chunk(
                    body, sep, chunk, chunk_w, next_start, prepend_cp and seg_idx == 0, last_emitted_t, out
                )
                start_idx = end_idx
        else:
            last_emitted_t = self._map_phrase_to_chunk(
                prepared, "", clean_tokens, weights, None, prepend_cp, last_emitted_t, out
            )

        if emit_final_end:
            final_end = max([last_emitted_t] + [t["end"] for t in clean_tokens])
            out.append(self._format_word_time(final_end))
        return "".join(out)

    def _align_translation_xml_to_ttml(self, trans_xml: str, orig_tokens: list) -> str:
        valid_tokens = self._sanitize_orig_tokens(orig_tokens)

        trans_main_xml, trans_bg_xmls, trans_bg_first = self._split_role_spans(trans_xml, "x-bg")
        trans_main_plain = self._decode_plain_xml(trans_main_xml)
        trans_bg_plain = " ".join(s for s in (self._decode_plain_xml(b) for b in trans_bg_xmls) if s)

        if not valid_tokens:
            if not trans_bg_plain:
                return trans_main_plain
            bg_cp = self._format_bg_cp(trans_bg_plain)
            if not trans_main_plain:
                return bg_cp
            return f"{bg_cp} {trans_main_plain}" if trans_bg_first else f"{trans_main_plain} {bg_cp}"

        orig_main = [t for t in valid_tokens if not t["is_bg"]]
        orig_bg = [t for t in valid_tokens if t["is_bg"]]
        orig_bg_first = valid_tokens[0]["is_bg"]

        if not orig_main and orig_bg:
            if trans_bg_plain and trans_main_plain:
                full_bg = f"{trans_bg_plain} {trans_main_plain}" if trans_bg_first else f"{trans_main_plain} {trans_bg_plain}"
            elif trans_bg_plain:
                full_bg = trans_bg_plain
            else:
                full_bg = trans_main_plain
            return self._align_plain_to_tokens(full_bg, orig_bg, True, True)

        if not orig_bg:
            if trans_bg_plain:
                if not trans_main_plain:
                    return self._align_plain_to_tokens(trans_bg_plain, orig_main, True, True)
                combined = (
                    f"{self._format_bg_cp(trans_bg_plain)} {trans_main_plain}"
                    if trans_bg_first
                    else f"{trans_main_plain} {self._format_bg_cp(trans_bg_plain)}"
                )
                return self._align_plain_to_tokens(combined, orig_main, False, True)
            return self._align_plain_to_tokens(trans_main_plain, orig_main, False, True)

        bg_first = trans_bg_first if trans_bg_plain else orig_bg_first

        if not trans_bg_plain and trans_main_plain:
            split_res = self._split_paren_bg(trans_main_plain, bg_first)
            if split_res:
                trans_main_plain, trans_bg_plain = split_res

        if not trans_bg_plain:
            return self._align_plain_to_tokens(trans_main_plain, orig_main, False, True)
        if not trans_main_plain:
            return self._align_plain_to_tokens(trans_bg_plain, orig_bg, True, True)

        main_start = orig_main[0]["start"]
        main_end = orig_main[-1]["end"]
        bg_start = orig_bg[0]["start"]
        bg_end = orig_bg[-1]["end"]

        if bg_first:
            emit_first_end = main_start - bg_end >= 0.04 or main_start < bg_end
            bg_aligned = self._align_plain_to_tokens(trans_bg_plain, orig_bg, True, emit_first_end)
            main_aligned = self._align_plain_to_tokens(trans_main_plain, orig_main, False, True)
            return f"{bg_aligned} {main_aligned}"
        else:
            emit_first_end = bg_start - main_end >= 0.04 or bg_start < main_end
            main_aligned = self._align_plain_to_tokens(trans_main_plain, orig_main, False, emit_first_end)
            bg_aligned = self._align_plain_to_tokens(trans_bg_plain, orig_bg, True, True)
            return f"{main_aligned} {bg_aligned}"

    def _parse_ttml_to_lrc(self, ttml: str, client_storefront: str = None, offset_sec: float = 0.0) -> str:
        try:
            lines = []
            
            sf_lang = self._normalize_lyric_lang(client_storefront) if client_storefront else (self.lyrics_lang or self.storefront)
            target_prefix = self._target_prefix_for(sf_lang)
            is_hant = sf_lang in ['tw', 'hk', 'mo']
            is_cn = sf_lang == 'cn'

            trans_scope = ""
            any_scope = ""
            is_replacement = False
            any_is_replacement = False
            
            for div_match in re.finditer(r'(?is)<div[^>]*ttm:role="x-translation"[^>]*>(.*?)</div>', ttml):
                block_xml = div_match.group(0)
                block_content = div_match.group(1)
                lang_attr_match = re.search(r'xml:lang="([^"]+)"', block_xml, re.I)
                
                if not lang_attr_match:
                    if not any_scope: any_scope = block_content
                    continue
                    
                lang_val = lang_attr_match.group(1).lower()
                
                if is_hant and ('hant' in lang_val or lang_val in ['zh-tw', 'zh-hk', 'zh-mo']):
                    trans_scope = block_content
                    break
                elif is_cn and ('hans' in lang_val or lang_val in ['zh-cn', 'zh']):
                    trans_scope = block_content
                    break
                elif not is_hant and not is_cn and lang_val.startswith(target_prefix):
                    trans_scope = block_content
                    break

            if not trans_scope:
                old_scope_match = re.search(r'(?is)<translations[^>]*>(.*?)</translations>', ttml)
                if old_scope_match:
                    all_translations = old_scope_match.group(1)
                    for trans_match in re.finditer(r'(?is)<translation[^>]*>(.*?)</translation>', all_translations):
                        node_xml = trans_match.group(0)
                        node_content = trans_match.group(1)
                        open_tag = node_xml.split(">", 1)[0].lower()
                        node_is_repl = 'type="replacement"' in open_tag or "type='replacement'" in open_tag
                        lang_attr_match = re.search(r'xml:lang="([^"]+)"', node_xml, re.I)
                        
                        if not lang_attr_match:
                            if not any_scope:
                                any_scope = node_content
                                any_is_replacement = node_is_repl
                            continue
                            
                        lang_val = lang_attr_match.group(1).lower()
                        if is_hant and ('hant' in lang_val or lang_val in ['zh-tw', 'zh-hk', 'zh-mo']):
                            trans_scope = node_content
                            is_replacement = node_is_repl
                            break
                        elif is_cn and ('hans' in lang_val or lang_val in ['zh-cn', 'zh']):
                            trans_scope = node_content
                            is_replacement = node_is_repl
                            break
                        elif not is_hant and not is_cn and lang_val.startswith(target_prefix):
                            trans_scope = node_content
                            is_replacement = node_is_repl
                            break

            if not trans_scope:
                trans_scope = any_scope
                is_replacement = any_is_replacement
            
            main_ttml = re.sub(r'(?is)<div[^>]*ttm:role="x-translation"[^>]*>.*?</div>', '', ttml)
            main_ttml = re.sub(r'(?is)<translations[^>]*>.*?</translations>', '', main_ttml)
            
            p_pattern = r'(?is)<p\b([^>]*)>(.*?)</p>'
            p_items = []
            for match in re.finditer(p_pattern, main_ttml):
                attrs = match.group(1)
                raw_content = match.group(2)
                begin_match = re.search(r'(?i)begin="([^"]+)"', attrs)
                b_sec = self._parse_time_seconds(begin_match.group(1)) if begin_match else None
                begin_sec = max(b_sec + offset_sec, 0.0) if b_sec is not None else None
                p_items.append((attrs, raw_content, begin_match is not None, begin_sec))

            for p_idx, (attrs, raw_content, has_begin, begin_sec) in enumerate(p_items):
                timestamp = (
                    self._format_line_time(begin_sec)
                    if begin_sec is not None
                    else ("[00:00.00]" if has_begin else "")
                )

                next_line_start = None
                if begin_sec is not None:
                    for _, nc, _, nb in p_items[p_idx + 1:]:
                        if nb is not None and nb > begin_sec + 0.02 and re.sub(r'<[^>]+>', '', nc).strip():
                            next_line_start = nb
                            break

                cleaned_content, inline_trans_list, _ = self._split_role_spans(raw_content, "x-translation")
                trans_raw_xml = " ".join(inline_trans_list)

                original_text, orig_tokens = self._extract_ttml_line(cleaned_content, True, offset_sec, next_line_start)

                if not trans_raw_xml.strip() and trans_scope:
                    key_match = re.search(r'(?i)itunes:key="([^"]+)"', attrs)
                    if key_match:
                        itunes_key = key_match.group(1)
                        needle_a = f'itunes:key="{itunes_key}"'
                        needle_b = f'for="{itunes_key}"'
                        pos = trans_scope.find(needle_a)
                        if pos == -1:
                            pos = trans_scope.find(needle_b)
                        if pos != -1:
                            gt_rel = trans_scope.find(">", pos)
                            if gt_rel != -1:
                                content_start = gt_rel + 1
                                end_p = trans_scope.find("</p>", content_start)
                                end_t = trans_scope.find("</text>", content_start)
                                if end_p != -1 and (end_t == -1 or end_p < end_t):
                                    e_idx = end_p
                                else:
                                    e_idx = end_t
                                if e_idx != -1:
                                    trans_raw_xml = trans_scope[content_start:e_idx]

                if trans_raw_xml.strip():
                    t_text, t_toks = self._extract_ttml_line(trans_raw_xml, True, offset_sec, next_line_start)
                    if t_toks or not orig_tokens:
                        trans_text = t_text
                    else:
                        trans_text = self._align_translation_xml_to_ttml(trans_raw_xml, orig_tokens)
                else:
                    trans_text = ""
                            
                if is_replacement and trans_text:
                    lines.append(f"{timestamp}{trans_text}")
                else:
                    if original_text:
                        lines.append(f"{timestamp}{original_text}")
                    if trans_text:
                        lines.append(f"{timestamp}{trans_text}")
                                
            return "\n".join(lines)
            
        except Exception:
            return ""

    async def get_similar_artists(self, artist_id: str, name: str = "") -> list:
        cache_key = f"{self.storefront}_{artist_id}"
        if cache_key in self.similar_artists_cache:
            return self.similar_artists_cache[cache_key]

        async def _fetch():
            if cache_key in self.similar_artists_cache:
                return self.similar_artists_cache[cache_key]
            result = await self._fetch_similar_artists_uncached(artist_id, name)
            self.similar_artists_cache[cache_key] = result
            return result

        return await self._dedupe(f"similar_artists_{cache_key}", _fetch)

    async def _fetch_similar_artists_uncached(self, artist_id: str, name: str = "") -> list:
        async def fetch_api_similar(aid: str, client: httpx.AsyncClient) -> list:
            related_nodes = []
            try:
                us_items = []
                amp_us_url = f"https://amp-api.music.apple.com/v1/catalog/us/artists/{aid}/view/similar-artists"
                amp_resp = await client.get(
                    amp_us_url,
                    headers=self.headers,
                    params={"l": "zh-Hans-CN", "limit": "20", "platform": "web"}
                )
                if amp_resp.status_code == 200:
                    us_items = amp_resp.json().get("data", []) or []

                if not us_items:
                    us_url = f"{self.base_url}/catalog/us/artists/{aid}?views=similar-artists"
                    us_resp = await client.get(us_url, headers=self.headers)
                    if us_resp.status_code == 200:
                        us_data = us_resp.json().get("data", [])
                        if us_data:
                            us_items = us_data[0].get("views", {}).get("similar-artists", {}).get("data", []) or []

                if us_items:
                    if self.storefront == "us":
                        return us_items

                    ids = [str(i.get("id")) for i in us_items if i.get("id")][:30]
                    c_map = {}
                    if ids:
                        local_url = f"{self.base_url}/catalog/{self.storefront}/artists?ids={','.join(ids)}"
                        local_resp = await client.get(local_url, headers=self.headers)
                        if local_resp.status_code == 200:
                            for item in local_resp.json().get("data", []):
                                if item.get("id"):
                                    c_map[str(item["id"])] = item

                    for item in us_items[:20]:
                        iid = str(item.get("id"))
                        merged = dict(item)
                        us_attr = dict(item.get("attributes", {}))
                        if iid in c_map:
                            local_attr = dict(c_map[iid].get("attributes", {}))
                            if not local_attr.get("artwork", {}).get("url") and us_attr.get("artwork", {}).get("url"):
                                local_attr["artwork"] = us_attr["artwork"]
                            merged["attributes"] = local_attr
                        else:
                            if "url" in us_attr:
                                us_attr["url"] = us_attr["url"].replace("/us/", f"/{self.storefront}/")
                            merged["attributes"] = us_attr
                        related_nodes.append(merged)
            except Exception:
                pass
                
            return related_nodes

        client = self._get_http_client()
        initial_similar = await fetch_api_similar(artist_id, client)
        
        if initial_similar:
            seen_ids = {str(artist_id)}
            final_results = []
            
            for art in initial_similar:
                    art_id = str(art.get("id"))
                    if not art_id or art_id in seen_ids:
                        continue
                        
                    attr = art.get("attributes", {})
                    artwork_url = attr.get("artwork", {}).get("url", "")
                    if not artwork_url:
                        continue
                        
                    pic_url = self.format_artwork(artwork_url)
                    if not pic_url:
                        continue
                        
                    seen_ids.add(art_id)
                    final_results.append({
                        "id": f"artist_{art_id}", 
                        "name": attr.get("name", "Unknown"),
                        "coverArt": f"artist_{art_id}", 
                        "artistImageUrl": pic_url,
                        "smallImageUrl": pic_url, 
                        "mediumImageUrl": pic_url, 
                        "largeImageUrl": pic_url,
                        "albumCount": 1
                    })
                    
            if final_results:
                return final_results
                    
        import urllib.parse
        import re
        from bs4 import BeautifulSoup
        
        name_slug = urllib.parse.quote(name.lower().replace(' ', '-')) if name else "artist"
        url = f"https://music.apple.com/us/artist/{name_slug}/{artist_id}/see-all?section=similar-artists"
        
        headers = {
            'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36',
            'Accept-Language': 'en-US,en;q=0.9',
            'Cookie': 'geo=US' 
        }
        
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            try:
                resp = await client.get(url, headers=headers)
                url_str = str(resp.url)
                
                if '/new' in url_str or '/browse' in url_str or '/room/' in url_str or '/grouping/' in url_str:
                    return []
                
                soup = BeautifulSoup(resp.text, 'html.parser')
                li_items = soup.find_all('li', class_='grid-item')
                
                related = []
                for li in li_items:
                    target_href = ""
                    for a in li.find_all('a'):
                        link = a.get('href', '')
                        if link and ('/artist/' in link or re.search(r'\d{5,}', link)):
                            target_href = link
                            break
                            
                    if not target_href: 
                        continue
                        
                    href_clean = target_href.split('?')[0].rstrip('/')
                    rel_id = href_clean.split('/')[-1]
                    
                    if not rel_id.isdigit():
                        m = re.search(r'/artist/[^/]+/(\d+)', target_href)
                        if m: 
                            rel_id = m.group(1)
                        else:
                            m2 = re.search(r'/(\d{5,})', target_href)
                            if m2: rel_id = m2.group(1)
                            else: continue
                            
                    rel_name = "未知"
                    title_elem = li.find(attrs={'data-testid': re.compile(r'title', re.I)})
                    if title_elem:
                        rel_name = title_elem.text.strip()
                    else:
                        for a in li.find_all('a'):
                            if a.get('aria-label'):
                                rel_name = a.get('aria-label').strip()
                                break
                        if rel_name == "未知":
                            rel_name = li.text.replace('\n', ' ').strip()

                    img_url = ""
                    source = li.find('source')
                    if source and source.get('srcset'):
                        img_url = source.get('srcset').split(',')[0].split()[0]
                    else:
                        img = li.find('img')
                        if img and img.get('src'):
                            img_url = img.get('src')
                    
                    if img_url:
                        img_url = re.sub(r'/\d+x\d+[a-zA-Z0-9-]*\.[a-zA-Z]+', '/800x800bb.jpg', img_url)
                        
                    related.append({
                        "id": f"artist_{rel_id}", "name": rel_name,
                        "coverArt": f"artist_{rel_id}", "artistImageUrl": img_url,
                        "smallImageUrl": img_url, "mediumImageUrl": img_url, "largeImageUrl": img_url,
                        "albumCount": 1
                    })
                
                return related
            except Exception:
                return []

    _top_albums_cache = {}
    _top_albums_lock = asyncio.Lock()

    async def get_top_100_albums(self) -> list:
        cache_key = f"top_albums_v3_{self.storefront}"
        
        cached_data = await self._read_file_cache(cache_key, 43200)
        if cached_data:
            return cached_data

        async def _fetch():
            cached_again = await self._read_file_cache(cache_key, 43200)
            if cached_again:
                return cached_again
            return await self._fetch_top_100_albums_uncached(cache_key)

        return await self._dedupe(cache_key, _fetch)

    async def _fetch_top_100_albums_uncached(self, cache_key: str) -> list:
        sf = self.storefront
        default_lang = self._lang_param_for(sf).split(",")[0]
        client = self._get_http_client()
        try:
            base_qs = (
                f"art%5Burl%5D=c%2Cf&extend=artistUrl%2CeditorialArtwork%2CplainEditorialNotes"
                f"&extend%5Bstation-events%5D=editorialVideo"
                f"&fields%5Balbums%5D=artistName%2CartistUrl%2Cartwork%2CaudioTraits%2CcontentRating%2CeditorialArtwork%2CplainEditorialNotes%2CeditorialNotes%2CgenreNames%2CisSingle%2Cname%2CplayParams%2CreleaseDate%2Curl%2CtrackCount%2Cupc"
                f"&fields%5Bartists%5D=name%2Curl%2Cartwork%2CeditorialArtwork%2CgenreNames%2CplainEditorialNotes"
                f"&format%5Bresources%5D=map"
                f"&include%5Balbums%5D=artists"
                f"&include%5Beditorial-elements%5D=children%2Ccontents%2Croom"
                f"&include%5Bmusic-videos%5D=artists&include%5Bsongs%5D=artists"
                f"&include%5Bstations%5D=events%2Cradio-show"
                f"&l={default_lang}&omit%5Bresource%3Aartists%5D=autos&platform=web&relate%5Bsongs%5D=albums"
            )
            candidate_urls = [
                f"https://amp-api-edge.music.apple.com/v1/editorial/{sf}/groupings?{base_qs}&name=music",
                f"https://amp-api-edge.music.apple.com/v1/editorial/{sf}/groupings?{base_qs}&name=music&tabs=nonsubscriber",
                f"https://amp-api-edge.music.apple.com/v1/editorial/{sf}/groupings?{base_qs}&name=new",
            ]

            best_score = -1
            room_id = ""
            lang = default_lang
            fallback_album_ids = []
            grouping_albums_map = {}
            grouping_artists_map = {}

            def score_candidate(name_raw: str, attr: dict) -> int:
                score = 0
                if str(attr.get("editorialElementKind") or "") == "326":
                    score += 500
                res_types = attr.get("resourceTypes") or []
                if "albums" in res_types:
                    score += 300
                name = str(name_raw or "").strip().lower()
                if any(bad in name for bad in ("dj", "混音", "mix", "歌单", "playlist", "电台", "radio", "video", "mv", "视频")):
                    return -5000
                if name in ("本周新发行", "最新发行", "新发行", "最新专辑", "latest releases", "new releases"):
                    score += 10000
                elif any(kw in name for kw in ("本周新发行", "最新发行", "新发行", "最新专辑", "latest release", "new release")):
                    score += 5000
                elif "新" in name or any(kw in name for kw in ("new", "latest", "release")):
                    score += 200
                return score

            for g_url in candidate_urls:
                try:
                    resp = await client.get(g_url, headers=self.headers)
                    if resp.status_code != 200:
                        continue
                    data = resp.json()
                except Exception:
                    continue

                resources = data.get("resources") or {}
                cur_albums_map = dict(resources.get("albums") or {})
                cur_artists_map = dict(resources.get("artists") or {})
                rooms_map = resources.get("rooms") or {}
                elements_map = resources.get("editorial-elements") or {}

                def consider_node(node: dict, fallback_id: str = ""):
                    nonlocal best_score, room_id, lang, fallback_album_ids, grouping_albums_map, grouping_artists_map
                    if not isinstance(node, dict):
                        return
                    ntype = node.get("type")
                    if ntype not in ("editorial-elements", "rooms"):
                        return
                    nid = str(node.get("id") or fallback_id or "").strip()
                    if not nid:
                        return
                    attr = node.get("attributes") or {}
                    rels = node.get("relationships") or {}
                    notes = attr.get("editorialNotes") or attr.get("plainEditorialNotes") or {}
                    title_text = (
                        attr.get("name")
                        or attr.get("title")
                        or (notes.get("name") if isinstance(notes, dict) else "")
                        or ""
                    )
                    sc = score_candidate(title_text, attr)
                    if sc <= 0:
                        return
                    target_rid = ""
                    if ntype == "rooms":
                        target_rid = nid
                    else:
                        room_refs = (rels.get("room") or {}).get("data") or []
                        if room_refs and isinstance(room_refs[0], dict) and room_refs[0].get("id"):
                            target_rid = str(room_refs[0]["id"])
                        elif nid in rooms_map:
                            target_rid = nid
                        else:
                            target_rid = nid
                    direct_ids = [
                        str(ref["id"])
                        for ref in ((rels.get("contents") or {}).get("data") or [])
                        if isinstance(ref, dict) and ref.get("type") == "albums" and ref.get("id")
                    ]
                    cur_lang = default_lang
                    href = str(node.get("href") or "")
                    if "?l=" in href:
                        cur_lang = href.split("?l=")[1].split("&")[0] or default_lang
                    if sc > best_score:
                        best_score = sc
                        room_id = target_rid
                        lang = cur_lang
                        fallback_album_ids = direct_ids
                        grouping_albums_map = cur_albums_map
                        grouping_artists_map = cur_artists_map

                for eid, el in elements_map.items():
                    consider_node(el, str(eid))
                for rid, robj in rooms_map.items():
                    consider_node(robj, str(rid))

                if best_score < 5000:
                    def walk_fallback(val):
                        if isinstance(val, dict):
                            consider_node(val)
                            for v in val.values():
                                walk_fallback(v)
                        elif isinstance(val, list):
                            for it in val:
                                walk_fallback(it)
                    walk_fallback(data)

                if best_score >= 5000:
                    break

            items_out = []
            seen_ids = set()
            incomplete_albums = []
            artists_map = dict(grouping_artists_map)

            if room_id:
                fetch_url = (
                    f"https://amp-api-edge.music.apple.com/v1/editorial/{sf}/rooms/{room_id}"
                    f"?art%5Burl%5D=c%2Cf&extend=offers%2CseoDescription%2CseoTitle"
                    f"&extend%5Balbums%5D=artistUrl"
                    f"&fields%5Balbums%5D=artistName%2CartistUrl%2Cartwork%2CaudioTraits%2CcontentRating%2CeditorialArtwork%2CplainEditorialNotes%2CeditorialNotes%2CgenreNames%2CisSingle%2Cname%2CplayParams%2CreleaseDate%2Curl%2CtrackCount%2Cupc"
                    f"&format%5Bresources%5D=map&include%5Balbums%5D=artists%2Ccomposers"
                    f"&include%5Bsongs%5D=artists%2Ccomposers&l={lang}"
                    f"&omit%5Bresource%3Aartists%5D=autos&platform=web&relate%5Bsongs%5D=albums"
                )
                seen_urls = set()
                pages_fetched = 0

                while fetch_url and pages_fetched < 10:
                    if fetch_url in seen_urls:
                        break
                    seen_urls.add(fetch_url)
                    try:
                        room_resp = await client.get(fetch_url, headers=self.headers)
                        if room_resp.status_code != 200:
                            break
                        room_data = room_resp.json()
                        resources = room_data.get("resources") or {}
                        for arid, ar_obj in (resources.get("artists") or {}).items():
                            if isinstance(ar_obj, dict):
                                artists_map[str(arid)] = ar_obj

                        albums_map = dict(resources.get("albums") or {})
                        ordered_ids = []
                        contents_rel = {}

                        if pages_fetched == 0:
                            r_map = resources.get("rooms") or {}
                            r_obj = r_map.get(room_id) or (next(iter(r_map.values()), {}) if r_map else {})
                            contents_rel = (r_obj.get("relationships") or {}).get("contents") or {}
                            for ref in (contents_rel.get("data") or []):
                                if isinstance(ref, dict) and ref.get("type") == "albums" and ref.get("id"):
                                    ordered_ids.append(str(ref["id"]))

                        for ref in (room_data.get("data") or []):
                            if isinstance(ref, dict) and ref.get("type") == "albums" and ref.get("id"):
                                aid = str(ref["id"])
                                ordered_ids.append(aid)
                                if ref.get("attributes") and aid not in albums_map:
                                    albums_map[aid] = ref

                        for inc in (room_data.get("included") or []):
                            if isinstance(inc, dict) and inc.get("type") == "albums" and inc.get("id") and inc.get("attributes"):
                                albums_map.setdefault(str(inc["id"]), inc)

                        for aid in ordered_ids:
                            if aid in seen_ids:
                                continue
                            seen_ids.add(aid)
                            item = albums_map.get(aid)
                            if item and (item.get("attributes") or {}).get("name"):
                                self._hydrate_item_artists(item, artists_map)
                                items_out.append(item)
                            else:
                                incomplete_albums.append(aid)

                        for aid, item in albums_map.items():
                            aid_str = str(aid)
                            if aid_str in seen_ids:
                                continue
                            if isinstance(item, dict) and (item.get("attributes") or {}).get("name"):
                                seen_ids.add(aid_str)
                                self._hydrate_item_artists(item, artists_map)
                                items_out.append(item)

                        next_url = ""
                        if pages_fetched == 0:
                            next_url = contents_rel.get("next") or (contents_rel.get("links") or {}).get("next") or ""
                            if not next_url:
                                try:
                                    d0_contents = room_data["data"][0]["relationships"]["contents"]
                                    next_url = (
                                        d0_contents.get("next")
                                        or (d0_contents.get("links") or {}).get("next")
                                        or (d0_contents.get("links") or {}).get("related")
                                        or ""
                                    )
                                except (KeyError, IndexError, TypeError):
                                    pass
                            if not next_url:
                                next_url = room_data.get("next") or (room_data.get("links") or {}).get("next") or ""
                            if not next_url and not items_out and not incomplete_albums:
                                next_url = f"/v1/editorial/{sf}/rooms/{room_id}/contents?l={lang}&offset=0"
                        else:
                            next_url = room_data.get("next") or (room_data.get("links") or {}).get("next") or ""

                        if next_url:
                            next_full = next_url if next_url.startswith("http") else f"https://amp-api-edge.music.apple.com{next_url}"
                            parsed = urllib.parse.urlsplit(next_full)
                            q_dict = dict(urllib.parse.parse_qsl(parsed.query))
                            q_dict["l"] = lang
                            q_dict["art[url]"] = "f"
                            q_dict["format[resources]"] = "map"
                            q_dict["platform"] = "web"
                            q_dict["extend[albums]"] = "artistUrl"
                            q_dict["include[albums]"] = "artists,composers"
                            fetch_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(q_dict), ""))
                        else:
                            fetch_url = ""

                        pages_fetched += 1
                    except Exception as e:
                        print(f"[翻页抓取中断] {e}")
                        break

            if not items_out and not incomplete_albums and fallback_album_ids:
                for aid in fallback_album_ids:
                    if aid in seen_ids:
                        continue
                    seen_ids.add(aid)
                    item = grouping_albums_map.get(aid)
                    if item and (item.get("attributes") or {}).get("name"):
                        self._hydrate_item_artists(item, artists_map)
                        items_out.append(item)
                    else:
                        incomplete_albums.append(aid)

            if not items_out and not incomplete_albums:
                try:
                    chart_url = f"https://amp-api.music.apple.com/v1/catalog/{sf}/charts"
                    chart_resp = await client.get(
                        chart_url,
                        headers=self.headers,
                        params={"types": "albums", "limit": "50", "include": "artists", "l": default_lang}
                    )
                    if chart_resp.status_code == 200:
                        charts = (chart_resp.json().get("results") or {}).get("albums") or []
                        for ch in charts:
                            for item in (ch.get("data") or []):
                                aid = str(item.get("id") or "")
                                if aid and aid not in seen_ids and (item.get("attributes") or {}).get("name"):
                                    seen_ids.add(aid)
                                    items_out.append(item)
                except Exception:
                    pass

            for al in items_out:
                self._hydrate_item_artists(al, artists_map)

            if incomplete_albums:
                for i in range(0, len(incomplete_albums), 100):
                    chunk = incomplete_albums[i:i + 100]
                    ids_str = ",".join(chunk)
                    batch_url = f"https://amp-api.music.apple.com/v1/catalog/{sf}/albums?ids={ids_str}&include=artists&extend=editorialNotes&l={lang}"
                    try:
                        batch_resp = await client.get(batch_url, headers=self.headers)
                        if batch_resp.status_code == 200:
                            for item in (batch_resp.json().get("data") or []):
                                if item.get("id") and item.get("attributes"):
                                    items_out.append(item)
                    except Exception:
                        continue

            missing_traits_map = {
                str(al.get("id")): al
                for al in items_out
                if al.get("id") and not (al.get("attributes") or {}).get("audioTraits")
            }
            if missing_traits_map:
                missing_ids = list(missing_traits_map.keys())
                for i in range(0, len(missing_ids), 50):
                    chunk = missing_ids[i:i + 50]
                    ids_str = ",".join(chunk)
                    batch_url = f"https://amp-api.music.apple.com/v1/catalog/{sf}/albums?ids={ids_str}&l={lang}"
                    try:
                        batch_resp = await client.get(batch_url, headers=self.headers)
                        if batch_resp.status_code == 200:
                            for item in (batch_resp.json().get("data") or []):
                                aid = str(item.get("id") or "")
                                if aid in missing_traits_map:
                                    item_attr = item.get("attributes") or {}
                                    target_attr = missing_traits_map[aid].setdefault("attributes", {})
                                    if item_attr.get("audioTraits"):
                                        target_attr["audioTraits"] = item_attr["audioTraits"]
                                    if item_attr.get("contentRating") and not target_attr.get("contentRating"):
                                        target_attr["contentRating"] = item_attr["contentRating"]
                                    if item_attr.get("genreNames") and not target_attr.get("genreNames"):
                                        target_attr["genreNames"] = item_attr["genreNames"]
                    except Exception:
                        continue

            for al in items_out:
                attr = al.setdefault("attributes", {})
                if not attr.get("editorialNotes") and attr.get("plainEditorialNotes"):
                    attr["editorialNotes"] = attr["plainEditorialNotes"]
                artwork = attr.get("artwork")
                if not artwork or not isinstance(artwork, dict) or not artwork.get("url"):
                    ed_art = attr.get("editorialArtwork") or {}
                    found_cover = False
                    for _, v in ed_art.items():
                        if isinstance(v, dict) and v.get("url"):
                            attr["artwork"] = v
                            found_cover = True
                            break
                    if not found_cover:
                        attr["artwork"] = {"url": ""}
                else:
                    attr["artwork"] = artwork

            items_out.sort(key=lambda x: str((x.get("attributes") or {}).get("releaseDate") or "1970"), reverse=True)

            if items_out:
                await self._write_file_cache(cache_key, items_out)

            return items_out

        except Exception as e:
            print(f"[主页推荐] 获取真实数据失败: {e}")

        return []

    async def get_atmos_albums(self) -> list:
        cache_key = f"atmos_albums_v1_{self.storefront}"

        cached_data = await self._read_file_cache(cache_key, 43200)
        if cached_data:
            return cached_data

        async def _fetch():
            cached_again = await self._read_file_cache(cache_key, 43200)
            if cached_again:
                return cached_again
            return await self._fetch_atmos_albums_uncached(cache_key)

        return await self._dedupe(cache_key, _fetch)

    async def _fetch_atmos_albums_uncached(self, cache_key: str) -> list:
        room_ids = ["6737995014", "6737995017"]
        client = self._get_http_client()

        async def fetch_room(room_id: str):
            storefronts = [self.storefront]

            for sf in storefronts:
                lang = self._lang_param_for(sf).split(",")[0]
                fetch_url = (
                    f"https://amp-api-edge.music.apple.com/v1/editorial/{sf}/rooms/{room_id}"
                    f"?art%5Burl%5D=c%2Cf&extend=offers%2CseoDescription%2CseoTitle"
                    f"&extend%5Balbums%5D=artistUrl"
                    f"&fields%5Balbums%5D=artistName%2CartistUrl%2Cartwork%2CaudioTraits%2CcontentRating%2CeditorialArtwork%2CeditorialNotes%2CgenreNames%2CisSingle%2Cname%2CplayParams%2CreleaseDate%2Curl%2CtrackCount%2Cupc"
                    f"&format%5Bresources%5D=map&include%5Balbums%5D=artists%2Ccomposers"
                    f"&include%5Bsongs%5D=artists%2Ccomposers&l={lang}"
                    f"&omit%5Bresource%3Aartists%5D=autos&platform=web&relate%5Bsongs%5D=albums"
                )
                room_items = []
                room_seen = set()
                room_incomplete = []
                room_artists_map = {}
                seen_urls = set()
                pages_fetched = 0
                got_ok = False

                while fetch_url and pages_fetched < 30:
                    if fetch_url in seen_urls:
                        break
                    seen_urls.add(fetch_url)
                    try:
                        room_resp = await client.get(fetch_url, headers=self.headers)
                        if room_resp.status_code != 200:
                            break
                        got_ok = True
                        room_data = room_resp.json()
                        resources = room_data.get("resources", {}) or {}
                        for arid, ar_obj in (resources.get("artists") or {}).items():
                            if isinstance(ar_obj, dict):
                                room_artists_map[str(arid)] = ar_obj
                        albums_map = dict(resources.get("albums", {}) or {})
                        ordered_ids = []
                        contents_rel = {}

                        if pages_fetched == 0:
                            rooms_map = room_data.get("resources", {}).get("rooms", {}) or {}
                            room_obj = rooms_map.get(room_id) or (next(iter(rooms_map.values()), {}) if rooms_map else {})
                            contents_rel = room_obj.get("relationships", {}).get("contents", {}) or {}
                            for ref in (contents_rel.get("data") or []):
                                if isinstance(ref, dict) and ref.get("type") == "albums" and ref.get("id"):
                                    ordered_ids.append(str(ref["id"]))

                        for ref in (room_data.get("data") or []):
                            if isinstance(ref, dict) and ref.get("type") == "albums" and ref.get("id"):
                                aid = str(ref["id"])
                                ordered_ids.append(aid)
                                if ref.get("attributes") and aid not in albums_map:
                                    albums_map[aid] = ref

                        for inc in (room_data.get("included") or []):
                            if isinstance(inc, dict) and inc.get("type") == "albums" and inc.get("id") and inc.get("attributes"):
                                albums_map.setdefault(str(inc["id"]), inc)

                        for aid in ordered_ids:
                            if aid in room_seen:
                                continue
                            room_seen.add(aid)
                            item = albums_map.get(aid)
                            if item and item.get("attributes") and item["attributes"].get("name"):
                                room_items.append(item)
                            else:
                                room_incomplete.append(aid)

                        for aid, item in albums_map.items():
                            aid_str = str(aid)
                            if aid_str in room_seen:
                                continue
                            if isinstance(item, dict) and item.get("attributes") and item["attributes"].get("name"):
                                room_seen.add(aid_str)
                                room_items.append(item)

                        next_url = ""
                        if pages_fetched == 0:
                            next_url = contents_rel.get("next") or contents_rel.get("links", {}).get("next", "")
                            if not next_url:
                                try:
                                    d0_contents = room_data["data"][0]["relationships"]["contents"]
                                    next_url = d0_contents.get("next") or d0_contents.get("links", {}).get("next") or d0_contents.get("links", {}).get("related", "")
                                except (KeyError, IndexError, TypeError):
                                    pass
                            if not next_url:
                                next_url = room_data.get("next") or room_data.get("links", {}).get("next", "")
                            if not next_url and not room_items and not room_incomplete:
                                next_url = f"/v1/editorial/{sf}/rooms/{room_id}/contents?l={lang}&offset=0"
                        else:
                            next_url = room_data.get("next") or room_data.get("links", {}).get("next", "")

                        if next_url:
                            next_full = next_url if next_url.startswith("http") else f"https://amp-api-edge.music.apple.com{next_url}"
                            parsed = urllib.parse.urlsplit(next_full)
                            q_dict = dict(urllib.parse.parse_qsl(parsed.query))
                            q_dict["l"] = lang
                            q_dict["art[url]"] = "f"
                            q_dict["format[resources]"] = "map"
                            q_dict["platform"] = "web"
                            q_dict["extend[albums]"] = "artistUrl"
                            q_dict["include[albums]"] = "artists,composers"
                            fetch_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(q_dict), ""))
                        else:
                            fetch_url = ""

                        pages_fetched += 1
                    except Exception as e:
                        print(f"[Atmos翻页抓取中断] room={room_id}: {e}")
                        break

                for al in room_items:
                    self._hydrate_item_artists(al, room_artists_map)

                if got_ok and (room_items or room_incomplete):
                    return sf, room_items, room_incomplete

            return self.storefront, [], []

        room_results = await asyncio.gather(*(fetch_room(rid) for rid in room_ids), return_exceptions=True)

        items_out = []
        seen_ids = set()
        incomplete_by_sf = {}

        for res in room_results:
            if isinstance(res, Exception) or not isinstance(res, tuple):
                continue
            sf_used, r_items, r_incomplete = res
            for al in r_items:
                aid = str(al.get("id", ""))
                if not aid or aid in seen_ids:
                    continue
                seen_ids.add(aid)
                items_out.append(al)
            if r_incomplete:
                incomplete_by_sf.setdefault(sf_used, []).extend(r_incomplete)

        for sf_used, inc_ids in incomplete_by_sf.items():
            pending_ids = []
            for aid in inc_ids:
                if aid and aid not in seen_ids:
                    seen_ids.add(aid)
                    pending_ids.append(aid)
            for i in range(0, len(pending_ids), 100):
                chunk = pending_ids[i:i + 100]
                ids_str = ",".join(chunk)
                batch_url = f"https://amp-api.music.apple.com/v1/catalog/{sf_used}/albums?ids={ids_str}&include=artists,composers&extend=editorialNotes"
                try:
                    batch_resp = await client.get(batch_url, headers=self.headers)
                    if batch_resp.status_code == 200:
                        for item in batch_resp.json().get("data", []):
                            if item.get("id") and item.get("attributes"):
                                items_out.append(item)
                except Exception:
                    continue

        for al in items_out:
            attr = al.setdefault("attributes", {})
            traits = list(attr.get("audioTraits") or [])
            if not any("atmos" in str(t).lower() or "spatial" in str(t).lower() for t in traits):
                traits.append("atmos")
            attr["audioTraits"] = traits

            artwork = attr.get("artwork")
            if not artwork or not isinstance(artwork, dict) or not artwork.get("url"):
                ed_art = attr.get("editorialArtwork", {})
                found_cover = False
                for k, v in ed_art.items():
                    if isinstance(v, dict) and v.get("url"):
                        attr["artwork"] = v
                        found_cover = True
                        break
                if not found_cover:
                    attr["artwork"] = {"url": ""}
            else:
                attr["artwork"] = artwork

        if items_out:
            await self._write_file_cache(cache_key, items_out)

        return items_out

    @staticmethod
    def _is_square_artwork(art: Any) -> bool:
        if not isinstance(art, dict) or not art.get("url"):
            return False
        w = int(art.get("width") or 0)
        h = int(art.get("height") or 0)
        if w > 0 and h > 0:
            ratio = w / h
            return 0.8 <= ratio <= 1.25
        return False

    def _pick_playlist_artwork(self, attr: dict) -> dict:
        if not isinstance(attr, dict):
            return {"url": ""}

        def _finalize(art: dict) -> dict:
            if not isinstance(art, dict) or not art.get("url"):
                return {"url": ""}
            out = dict(art)
            u = str(out["url"])
            if not self._is_square_artwork(out) and "{c}" in u:
                out["url"] = u.replace("{c}", "cc")
            return out

        ed_video = attr.get("editorialVideo") or {}
        if isinstance(ed_video, dict):
            for k in ("motionSquareVideo1x1", "motionDetailSquare", "motionSquareVideo"):
                v = ed_video.get(k)
                if isinstance(v, dict):
                    pf = v.get("previewFrame")
                    if isinstance(pf, dict) and pf.get("url"):
                        return _finalize(pf)
            for v in ed_video.values():
                if isinstance(v, dict):
                    pf = v.get("previewFrame")
                    if self._is_square_artwork(pf):
                        return _finalize(pf)

        ed_art = attr.get("editorialArtwork") or {}
        if isinstance(ed_art, dict):
            for k in ("staticDetailSquare", "subscriptionCover", "originalFlowcaseBrick"):
                v = ed_art.get(k)
                if isinstance(v, dict) and v.get("url"):
                    return _finalize(v)
            for v in ed_art.values():
                if self._is_square_artwork(v):
                    return _finalize(v)

        base_art = attr.get("artwork")
        if self._is_square_artwork(base_art):
            return _finalize(base_art)

        if isinstance(ed_video, dict):
            for k in ("motionDetailTall", "motionTallVideo3x4"):
                v = ed_video.get(k)
                if isinstance(v, dict):
                    pf = v.get("previewFrame")
                    if isinstance(pf, dict) and pf.get("url"):
                        return _finalize(pf)
            for v in ed_video.values():
                if isinstance(v, dict):
                    pf = v.get("previewFrame")
                    if isinstance(pf, dict) and pf.get("url"):
                        return _finalize(pf)

        if isinstance(ed_art, dict):
            for k in ("staticDetailTall", "subscriptionHero", "superHeroWide", "storeFlowcase"):
                v = ed_art.get(k)
                if isinstance(v, dict) and v.get("url"):
                    return _finalize(v)
            for v in ed_art.values():
                if isinstance(v, dict) and v.get("url"):
                    w = int(v.get("width") or 0)
                    h = int(v.get("height") or 0)
                    if w <= 0 or h <= 0 or (w / h) <= 2.2:
                        return _finalize(v)

        if isinstance(ed_video, dict):
            for k in ("motionSquareVideo1x1", "motionDetailSquare", "motionSquareVideo", "motionDetailTall", "motionTallVideo3x4"):
                v = ed_video.get(k)
                if isinstance(v, dict) and v.get("video"):
                    return {"url": str(v["video"]), "isMotionVideo": True}
            for v in ed_video.values():
                if isinstance(v, dict) and v.get("video"):
                    return {"url": str(v["video"]), "isMotionVideo": True}

        if isinstance(base_art, dict) and base_art.get("url"):
            return dict(base_art)
        return {"url": ""}

    async def get_mv_room_items(self) -> list:
        cache_key = self.mv_rooms_cache_key

        cached_data = await self._read_file_cache(cache_key, 43200)
        if cached_data:
            return cached_data

        async def _fetch():
            cached_again = await self._read_file_cache(cache_key, 43200)
            if cached_again:
                return cached_again
            return await self._fetch_mv_room_items_uncached(cache_key)

        return await self._dedupe(cache_key, _fetch)

    async def _fetch_mv_room_items_uncached(self, cache_key: str) -> list:
        room_specs = [
            ("6737138654", 0),
            ("6737138652", 1),
            ("6737138653", 2),
            ("6737138990", 3),
        ]
        client = self._get_http_client()

        async def fetch_room(room_id: str, priority: int):
            storefronts = [self.storefront]

            for sf in storefronts:
                lang = self._lang_param_for(sf).split(",")[0]
                fetch_url = (
                    f"https://amp-api-edge.music.apple.com/v1/editorial/{sf}/rooms/{room_id}"
                    f"?art%5Burl%5D=c%2Cf&extend=editorialArtwork%2CeditorialVideo%2Coffers%2CseoDescription%2CseoTitle"
                    f"&extend%5Balbums%5D=artistUrl&extend%5Bplaylists%5D=editorialArtwork%2CeditorialVideo%2CeditorialNotes"
                    f"&fields%5Balbums%5D=artistName%2CartistUrl%2Cartwork%2CaudioTraits%2CcontentRating%2CeditorialArtwork%2CeditorialNotes%2CgenreNames%2CisSingle%2Cname%2CplayParams%2CreleaseDate%2Curl%2CtrackCount%2Cupc"
                    f"&format%5Bresources%5D=map&include%5Balbums%5D=artists%2Ccomposers"
                    f"&include%5Bmusic-videos%5D=artists"
                    f"&include%5Bsongs%5D=artists%2Ccomposers&l={lang}"
                    f"&omit%5Bresource%3Aartists%5D=autos&platform=web&relate%5Bsongs%5D=albums"
                )
                playlists_map = {}
                albums_map = {}
                videos_map = {}
                artists_map = {}
                ordered_refs = []
                seen_refs = set()
                seen_urls = set()
                room_title = ""
                room_desc = ""
                pages_fetched = 0
                got_ok = False

                while fetch_url and pages_fetched < 20:
                    if fetch_url in seen_urls:
                        break
                    seen_urls.add(fetch_url)
                    try:
                        room_resp = await client.get(fetch_url, headers=self.headers)
                        if room_resp.status_code != 200:
                            break
                        got_ok = True
                        room_data = room_resp.json()
                        resources = room_data.get("resources", {}) or {}
                        for k, v in (resources.get("playlists") or {}).items():
                            if isinstance(v, dict):
                                playlists_map[str(k)] = v
                        for k, v in (resources.get("albums") or {}).items():
                            if isinstance(v, dict):
                                albums_map[str(k)] = v
                        for k, v in (resources.get("music-videos") or {}).items():
                            if isinstance(v, dict):
                                videos_map[str(k)] = v
                        for k, v in (resources.get("artists") or {}).items():
                            if isinstance(v, dict):
                                artists_map[str(k)] = v

                        contents_rel = {}
                        if pages_fetched == 0:
                            rooms_map = resources.get("rooms", {}) or {}
                            room_obj = rooms_map.get(room_id) or (next(iter(rooms_map.values()), {}) if rooms_map else {})
                            if isinstance(room_obj, dict):
                                r_attr = room_obj.get("attributes", {}) or {}
                                r_notes = r_attr.get("editorialNotes") or r_attr.get("description") or {}
                                room_title = str(
                                    r_attr.get("title")
                                    or r_attr.get("name")
                                    or (r_notes.get("name") if isinstance(r_notes, dict) else "")
                                    or r_attr.get("seoTitle")
                                    or ""
                                ).strip()
                                if isinstance(r_notes, dict):
                                    room_desc = re.sub(r'<[^>]+>', '', str(r_notes.get("standard") or r_notes.get("short") or "")).strip()
                                contents_rel = room_obj.get("relationships", {}).get("contents", {}) or {}
                                for ref in (contents_rel.get("data") or []):
                                    if isinstance(ref, dict) and ref.get("id") and ref.get("type"):
                                        rk = (str(ref["type"]), str(ref["id"]))
                                        if rk not in seen_refs:
                                            seen_refs.add(rk)
                                            ordered_refs.append(rk)

                        for inc in (room_data.get("included") or []):
                            if isinstance(inc, dict) and inc.get("id") and inc.get("attributes"):
                                itype, iid = str(inc.get("type") or ""), str(inc["id"])
                                if itype == "playlists":
                                    playlists_map.setdefault(iid, inc)
                                elif itype == "albums":
                                    albums_map.setdefault(iid, inc)
                                elif itype == "music-videos":
                                    videos_map.setdefault(iid, inc)

                        for ref in (room_data.get("data") or []):
                            if isinstance(ref, dict) and ref.get("id") and ref.get("type") in ("playlists", "albums", "music-videos"):
                                rtype, rid = str(ref["type"]), str(ref["id"])
                                if ref.get("attributes"):
                                    if rtype == "playlists":
                                        playlists_map.setdefault(rid, ref)
                                    elif rtype == "albums":
                                        albums_map.setdefault(rid, ref)
                                    elif rtype == "music-videos":
                                        videos_map.setdefault(rid, ref)
                                rk = (rtype, rid)
                                if rk not in seen_refs:
                                    seen_refs.add(rk)
                                    ordered_refs.append(rk)

                        next_url = ""
                        if pages_fetched == 0:
                            next_url = contents_rel.get("next") or contents_rel.get("links", {}).get("next", "")
                            if not next_url:
                                try:
                                    d0_contents = room_data["data"][0]["relationships"]["contents"]
                                    next_url = d0_contents.get("next") or d0_contents.get("links", {}).get("next") or d0_contents.get("links", {}).get("related", "")
                                except (KeyError, IndexError, TypeError):
                                    pass
                            if not next_url:
                                next_url = room_data.get("next") or room_data.get("links", {}).get("next", "")
                            if not next_url and not ordered_refs and not playlists_map and not albums_map and not videos_map:
                                next_url = f"/v1/editorial/{sf}/rooms/{room_id}/contents?l={lang}&offset=0"
                        else:
                            next_url = room_data.get("next") or room_data.get("links", {}).get("next", "")

                        if next_url:
                            next_full = next_url if next_url.startswith("http") else f"https://amp-api-edge.music.apple.com{next_url}"
                            parsed = urllib.parse.urlsplit(next_full)
                            q_dict = dict(urllib.parse.parse_qsl(parsed.query))
                            q_dict["l"] = lang
                            q_dict["art[url]"] = "f"
                            q_dict["format[resources]"] = "map"
                            q_dict["platform"] = "web"
                            q_dict["extend"] = "editorialArtwork,editorialVideo,offers,seoDescription,seoTitle"
                            q_dict["extend[albums]"] = "artistUrl"
                            q_dict["extend[playlists]"] = "editorialArtwork,editorialVideo,editorialNotes"
                            q_dict["include[albums]"] = "artists,composers"
                            q_dict["include[music-videos]"] = "artists"
                            fetch_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(q_dict), ""))
                        else:
                            fetch_url = ""
                        pages_fetched += 1
                    except Exception as e:
                        print(f"[MV Room抓取中断] room={room_id}: {e}")
                        break

                if not got_ok:
                    continue

                for pid in playlists_map.keys():
                    rk = ("playlists", str(pid))
                    if rk not in seen_refs:
                        seen_refs.add(rk)
                        ordered_refs.append(rk)
                for aid in albums_map.keys():
                    rk = ("albums", str(aid))
                    if rk not in seen_refs:
                        seen_refs.add(rk)
                        ordered_refs.append(rk)
                for vid in videos_map.keys():
                    rk = ("music-videos", str(vid))
                    if rk not in seen_refs:
                        seen_refs.add(rk)
                        ordered_refs.append(rk)

                if not ordered_refs:
                    continue

                missing_pls = [
                    rid for rtype, rid in ordered_refs
                    if rtype == "playlists" and (
                        not (playlists_map.get(rid) or {}).get("attributes")
                        or not self._is_square_artwork(self._pick_playlist_artwork((playlists_map.get(rid) or {}).get("attributes") or {}))
                    )
                ]
                async def _fetch_chunk(url: str):
                    try:
                        r = await client.get(url, headers=self.headers)
                        if r.status_code == 200:
                            return r.json().get("data") or []
                    except Exception:
                        pass
                    return []

                missing_als = [rid for rtype, rid in ordered_refs if rtype == "albums" and not (albums_map.get(rid) or {}).get("attributes")]
                missing_mvs = [rid for rtype, rid in ordered_refs if rtype == "music-videos" and not (videos_map.get(rid) or {}).get("attributes")]

                pl_tasks = [
                    _fetch_chunk(
                        f"https://amp-api.music.apple.com/v1/catalog/{sf}/playlists"
                        f"?ids={','.join(missing_pls[i:i + 25])}&l={lang}&art%5Burl%5D=f&platform=web"
                        f"&extend=editorialArtwork,editorialVideo,editorialNotes"
                    )
                    for i in range(0, len(missing_pls), 25)
                ]
                al_tasks = [
                    _fetch_chunk(
                        f"https://amp-api.music.apple.com/v1/catalog/{sf}/albums?ids={','.join(missing_als[i:i + 50])}&include=artists,composers&extend=editorialNotes&l={lang}"
                    )
                    for i in range(0, len(missing_als), 50)
                ]
                mv_tasks = [
                    _fetch_chunk(
                        f"https://amp-api.music.apple.com/v1/catalog/{sf}/music-videos?ids={','.join(missing_mvs[i:i + 50])}&include=artists&l={lang}"
                    )
                    for i in range(0, len(missing_mvs), 50)
                ]
                all_chunks = await asyncio.gather(*(pl_tasks + al_tasks + mv_tasks))
                p_end = len(pl_tasks)
                a_end = p_end + len(al_tasks)

                for data_list in all_chunks[:p_end]:
                    for pl in data_list:
                        pid = str(pl.get("id") or "")
                        if pid and pl.get("attributes"):
                            existing = playlists_map.get(pid)
                            if isinstance(existing, dict) and isinstance(existing.get("attributes"), dict):
                                merged_attr = dict(existing["attributes"])
                                merged_attr.update(pl["attributes"])
                                playlists_map[pid] = {**existing, "attributes": merged_attr}
                            else:
                                playlists_map[pid] = pl

                for data_list in all_chunks[p_end:a_end]:
                    for al in data_list:
                        if al.get("id") and al.get("attributes"):
                            albums_map[str(al["id"])] = al

                for data_list in all_chunks[a_end:]:
                    for mv in data_list:
                        if mv.get("id") and mv.get("attributes"):
                            videos_map[str(mv["id"])] = mv

                room_entries = []
                room_videos = []
                for rtype, rid in ordered_refs:
                    if rtype == "playlists":
                        pl = playlists_map.get(rid)
                        if not pl or not pl.get("attributes"):
                            continue
                        attr = pl["attributes"]
                        artwork = self._pick_playlist_artwork(attr)
                        notes = attr.get("editorialNotes") or attr.get("description") or {}
                        if not isinstance(notes, dict):
                            notes = {"standard": str(notes)}
                        rel_date = str(attr.get("lastModifiedDate") or "2026-01-01")[:10]
                        room_entries.append({
                            "id": f"apple_pl_{rid}",
                            "type": "mv_playlist",
                            "playlistId": rid,
                            "roomId": room_id,
                            "roomPriority": priority,
                            "attributes": {
                                "name": str(attr.get("name") or notes.get("name") or rid).strip(),
                                "artistName": str(attr.get("curatorName") or "Apple Music").strip(),
                                "artwork": artwork,
                                "releaseDate": rel_date,
                                "trackCount": int(attr.get("trackCount") or 1),
                                "editorialNotes": {
                                    "short": re.sub(r'<[^>]+>', '', str(notes.get("short") or "")).strip(),
                                    "standard": re.sub(r'<[^>]+>', '', str(notes.get("standard") or notes.get("short") or "")).strip()
                                },
                                "genreNames": ["Video"],
                                "url": str(attr.get("url") or "")
                            }
                        })
                    elif rtype == "albums":
                        al = albums_map.get(rid)
                        if not al or not al.get("attributes"):
                            continue
                        attr = dict(al["attributes"])
                        artwork = attr.get("artwork")
                        if not artwork or not isinstance(artwork, dict) or not artwork.get("url"):
                            ed_art = attr.get("editorialArtwork") or {}
                            artwork = next((v for v in ed_art.values() if isinstance(v, dict) and v.get("url")), {"url": ""})
                        attr["artwork"] = artwork
                        slim_al = {
                            "id": str(rid),
                            "type": "albums",
                            "roomId": room_id,
                            "roomPriority": priority,
                            "attributes": attr
                        }
                        self._hydrate_item_artists(al, artists_map)
                        if (al.get("relationships") or {}).get("artists"):
                            slim_al["relationships"] = {"artists": al["relationships"]["artists"]}
                        room_entries.append(slim_al)
                    elif rtype == "music-videos":
                        mv = videos_map.get(rid)
                        if mv and mv.get("attributes"):
                            self.music_video_cache[rid] = mv
                            room_videos.append(mv)

                if room_videos:
                    first_art = {"url": ""}
                    for v in room_videos:
                        va = (v.get("attributes") or {}).get("artwork")
                        if isinstance(va, dict) and va.get("url"):
                            first_art = va
                            break
                    latest_date = max(
                        (str((v.get("attributes") or {}).get("releaseDate") or "")[:10] for v in room_videos),
                        default="2026-01-01"
                    ) or "2026-01-01"
                    room_entries.append({
                        "id": f"virtual_mv_room_{room_id}",
                        "type": "mv_room_videos",
                        "roomId": room_id,
                        "roomPriority": priority,
                        "attributes": {
                            "name": room_title or "★ Videos ★",
                            "artistName": "MV视频",
                            "artwork": first_art,
                            "releaseDate": latest_date,
                            "trackCount": len(room_videos),
                            "editorialNotes": {"standard": room_desc or f"Apple Music MV视频 ({len(room_videos)})"},
                            "genreNames": ["Video"]
                        },
                        "videos": room_videos
                    })

                return priority, room_entries

            return priority, []

        room_results = await asyncio.gather(*(fetch_room(rid, prio) for rid, prio in room_specs), return_exceptions=True)

        valid_groups = [r for r in room_results if isinstance(r, tuple)]
        valid_groups.sort(key=lambda x: x[0])

        items_out = []
        seen_ids = set()
        for _, entries in valid_groups:
            for item in entries:
                iid = str(item.get("id") or "")
                if not iid or iid in seen_ids:
                    continue
                seen_ids.add(iid)
                items_out.append(item)

        if items_out:
            await self._write_file_cache(cache_key, items_out)
        return items_out

    async def get_mv_room_videos(self, room_id: str) -> dict:
        target_id = f"virtual_mv_room_{room_id}"
        items = await self.get_mv_room_items()
        for item in items:
            if str(item.get("id")) == target_id:
                for mv in (item.get("videos") or []):
                    vid = str(mv.get("id") or "")
                    if vid:
                        self.music_video_cache[vid] = mv
                return item
        return {}

    async def get_apple_playlist_detail(self, playlist_id: str) -> dict:
        pid = str(playlist_id or "").strip()
        if not pid:
            return {}
        cache_key = f"{self.storefront}_{pid}"
        if cache_key in self.apple_playlist_cache:
            return self.apple_playlist_cache[cache_key]

        async def _fetch():
            if cache_key in self.apple_playlist_cache:
                return self.apple_playlist_cache[cache_key]

            storefronts = [self.storefront]

            client = self._get_http_client()
            for sf in storefronts:
                lang = self._lang_param_for(sf).split(",")[0]
                url = f"https://amp-api.music.apple.com/v1/catalog/{sf}/playlists/{pid}"
                params = {
                    "include": "tracks",
                    "include[songs]": "artists,albums,composers",
                    "include[music-videos]": "artists",
                    "extend": "editorialNotes,editorialArtwork,editorialVideo",
                    "art[url]": "f",
                    "platform": "web",
                    "l": lang
                }
                try:
                    resp = await client.get(url, headers=self.headers, params=params)
                    if resp.status_code != 200:
                        continue
                    data = resp.json().get("data") or []
                    if not data:
                        continue
                    pl_obj = data[0]
                    tracks_rel = (pl_obj.get("relationships") or {}).get("tracks") or {}
                    tracks = list(tracks_rel.get("data") or [])
                    next_href = tracks_rel.get("next") or ""
                    pages = 0
                    while next_href and pages < 10:
                        nxt_full = next_href if next_href.startswith("http") else f"https://amp-api.music.apple.com{next_href}"
                        parsed = urllib.parse.urlsplit(nxt_full)
                        q_dict = dict(urllib.parse.parse_qsl(parsed.query))
                        q_dict["l"] = lang
                        q_dict["include[songs]"] = "artists,albums,composers"
                        q_dict["include[music-videos]"] = "artists"
                        nxt_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(q_dict), ""))
                        tr_resp = await client.get(nxt_url, headers=self.headers)
                        if tr_resp.status_code != 200:
                            break
                        tr_payload = tr_resp.json()
                        tr_data = tr_payload.get("data") or []
                        if not tr_data:
                            break
                        tracks.extend(tr_data)
                        next_href = tr_payload.get("next") or ""
                        pages += 1

                    for t in tracks:
                        if t.get("type") == "music-videos" and t.get("id") and t.get("attributes"):
                            self.music_video_cache[str(t["id"])] = t

                    pl_attr = dict(pl_obj.get("attributes") or {})
                    picked_art = self._pick_playlist_artwork(pl_attr)
                    if picked_art.get("url"):
                        pl_attr["artwork"] = picked_art
                    result = {
                        "id": pid,
                        "attributes": pl_attr,
                        "tracks": tracks
                    }
                    self.apple_playlist_cache[cache_key] = result
                    return result
                except Exception as e:
                    print(f"⚠️ [Apple Playlist] 获取歌单 {pid} 失败 (sf={sf}): {e}")
                    continue
            return {}

        return await self._dedupe(f"apple_pl_{cache_key}", _fetch)

    def _index_genres(self, genres_list: List[dict]):
        name_map = {}
        id_map = {}
        for g in (genres_list or []):
            gid = str(g.get("id") or "").strip()
            short_name = str(g.get("name") or "").strip()
            full_name = str(g.get("fullName") or "").strip()
            if not gid or not short_name:
                continue
            id_map[gid] = g
            for candidate in (short_name, full_name):
                c = candidate.strip().lower()
                if c:
                    name_map.setdefault(c, gid)
                if c.startswith("apple music "):
                    stripped = c[len("apple music "):].strip()
                    if stripped:
                        name_map.setdefault(stripped, gid)
            if "/" in short_name:
                for part in short_name.split("/"):
                    p = part.strip().lower()
                    if len(p) >= 2:
                        name_map.setdefault(p, gid)
            if short_name.endswith("音乐") and len(short_name) >= 4:
                name_map.setdefault(short_name[:-2].lower(), gid)
            if short_name.endswith("乐") and len(short_name) >= 3:
                name_map.setdefault(short_name[:-1].lower(), gid)

        alias_pairs = [
            ("古典", "古典音乐"),
            ("流行", "国际流行"),
            ("r&b/灵魂乐", "r&b"),
            ("基督教与福音", "基督教音乐"),
            ("华语流行", "c-pop"),
            ("国语流行", "c-pop"),
            ("粤语流行", "c-pop")
        ]
        for alias, target in alias_pairs:
            if alias not in name_map and target in name_map:
                name_map[alias] = name_map[target]

        self._genres_mem = genres_list
        self._genre_name_to_id = name_map
        self._genre_id_to_meta = id_map

    def _ensure_genres_indexed_sync(self):
        if self._genres_mem is not None:
            return
        cache_key = f"genres_room_6456176470_{self.storefront}"
        if self._file_cache_mem is None:
            self._file_cache_mem = self._load_file_cache_sync()
        cached_item = self._file_cache_mem.get(cache_key)
        if cached_item and isinstance(cached_item.get("data"), list) and cached_item["data"]:
            self._index_genres(cached_item["data"])

    def resolve_genre_id(self, genre_name: str) -> str:
        import hashlib
        g = str(genre_name or "").strip()
        if not g:
            return ""
        self._ensure_genres_indexed_sync()
        key = g.lower()
        if key in self._genre_name_to_id:
            return self._genre_name_to_id[key]
        if "/" in key:
            for part in key.split("/"):
                p = part.strip()
                if p in self._genre_name_to_id:
                    return self._genre_name_to_id[p]
        if len(key) >= 2 and self._genres_mem:
            for item in self._genres_mem:
                sn = str(item.get("name") or "").strip().lower()
                if sn and (key in sn or sn in key):
                    return str(item["id"])
        md5_id = hashlib.md5(g.encode("utf-8")).hexdigest()[:16]
        self._genre_md5_to_name[md5_id] = g
        return md5_id

    async def resolve_genre_target(self, genre_id_or_name: str):
        val = str(genre_id_or_name or "").strip()
        if not val:
            return "", ""
        if self._genres_mem is None:
            await self.get_genres()
        if val in self._genre_id_to_meta:
            return val, self._genre_id_to_meta[val].get("name", "")
        if val.isdigit():
            return val, ""
        if val in self._genre_md5_to_name:
            g_name = self._genre_md5_to_name[val]
            mapped = self._genre_name_to_id.get(g_name.lower(), "")
            if mapped:
                return mapped, g_name
            return "", g_name
        lower_val = val.lower()
        if lower_val in self._genre_name_to_id:
            cid = self._genre_name_to_id[lower_val]
            return cid, self._genre_id_to_meta.get(cid, {}).get("name", val)
        if "/" in lower_val:
            for part in lower_val.split("/"):
                p = part.strip()
                if p in self._genre_name_to_id:
                    cid = self._genre_name_to_id[p]
                    return cid, self._genre_id_to_meta.get(cid, {}).get("name", val)
        if len(lower_val) >= 2 and self._genres_mem:
            for item in self._genres_mem:
                sn = str(item.get("name") or "").strip().lower()
                if sn and (lower_val in sn or sn in lower_val):
                    return str(item["id"]), item.get("name", val)
        return "", val

    async def get_genres(self) -> list:
        cache_key = f"genres_room_6456176470_{self.storefront}"

        cached_data = await self._read_file_cache(cache_key, 43200)
        if cached_data:
            if self._genres_mem is None:
                self._index_genres(cached_data)
            return cached_data

        async def _fetch():
            cached_again = await self._read_file_cache(cache_key, 43200)
            if cached_again:
                if self._genres_mem is None:
                    self._index_genres(cached_again)
                return cached_again
            return await self._fetch_genres_uncached(cache_key)

        return await self._dedupe(cache_key, _fetch)

    async def _fetch_genres_uncached(self, cache_key: str) -> list:
        sf = self.storefront
        lang = self._lang_param_for(sf).split(",")[0]
        client = self._get_http_client()
        fetch_url = (
            f"https://amp-api-edge.music.apple.com/v1/editorial/{sf}/rooms/6456176470"
            f"?art%5Burl%5D=c%2Cf&extend=offers%2CseoDescription%2CseoTitle"
            f"&extend%5Balbums%5D=artistUrl"
            f"&fields%5Balbums%5D=artistName%2CartistUrl%2Cartwork%2CcontentRating%2CeditorialArtwork%2CeditorialNotes%2Cname%2CplayParams%2CreleaseDate%2Curl%2CtrackCount"
            f"&format%5Bresources%5D=map&include%5Balbums%5D=artists%2Ccomposers"
            f"&include%5Bsongs%5D=artists%2Ccomposers&l={lang}"
            f"&omit%5Bresource%3Aartists%5D=autos&platform=web&relate%5Bsongs%5D=albums"
        )

        genres_out = []
        seen_ids = set()
        seen_urls = set()
        pages_fetched = 0

        while fetch_url and pages_fetched < 10:
            if fetch_url in seen_urls:
                break
            seen_urls.add(fetch_url)
            try:
                resp = await client.get(fetch_url, headers=self.headers)
                if resp.status_code != 200:
                    break
                payload = resp.json()
                resources = payload.get("resources", {}) or {}
                curators_map = dict(resources.get("apple-curators", {}) or {})
                ordered_ids = []
                contents_rel = {}

                if pages_fetched == 0:
                    rooms_map = resources.get("rooms", {}) or {}
                    room_obj = rooms_map.get("6456176470") or (next(iter(rooms_map.values()), {}) if rooms_map else {})
                    contents_rel = room_obj.get("relationships", {}).get("contents", {}) or {}
                    for ref in (contents_rel.get("data") or []):
                        if isinstance(ref, dict) and ref.get("id"):
                            ordered_ids.append(str(ref["id"]))

                for ref in (payload.get("data") or []):
                    if isinstance(ref, dict) and ref.get("type") == "apple-curators" and ref.get("id"):
                        cid = str(ref["id"])
                        ordered_ids.append(cid)
                        if ref.get("attributes") and cid not in curators_map:
                            curators_map[cid] = ref

                for cid in ordered_ids:
                    if cid in seen_ids:
                        continue
                    item = curators_map.get(cid)
                    if not item or not item.get("attributes"):
                        continue
                    attr = item.get("attributes", {})
                    short_name = str(attr.get("shortName") or attr.get("name") or "").strip()
                    if not short_name:
                        continue
                    seen_ids.add(cid)
                    ed = attr.get("editorialNotes") or {}
                    genres_out.append({
                        "id": cid,
                        "name": short_name,
                        "fullName": str(attr.get("name") or short_name).strip(),
                        "cover": self.format_artwork((attr.get("artwork") or {}).get("url", "")),
                        "description": re.sub(r'<[^>]+>', '', str(ed.get("standard") or ed.get("short") or "")).strip()
                    })

                for cid, item in curators_map.items():
                    cid_str = str(cid)
                    if cid_str in seen_ids or not isinstance(item, dict) or not item.get("attributes"):
                        continue
                    attr = item.get("attributes", {})
                    short_name = str(attr.get("shortName") or attr.get("name") or "").strip()
                    if not short_name:
                        continue
                    seen_ids.add(cid_str)
                    ed = attr.get("editorialNotes") or {}
                    genres_out.append({
                        "id": cid_str,
                        "name": short_name,
                        "fullName": str(attr.get("name") or short_name).strip(),
                        "cover": self.format_artwork((attr.get("artwork") or {}).get("url", "")),
                        "description": re.sub(r'<[^>]+>', '', str(ed.get("standard") or ed.get("short") or "")).strip()
                    })

                next_url = ""
                if pages_fetched == 0:
                    next_url = contents_rel.get("next") or contents_rel.get("links", {}).get("next", "")
                    if not next_url:
                        next_url = payload.get("next") or payload.get("links", {}).get("next", "")
                else:
                    next_url = payload.get("next") or payload.get("links", {}).get("next", "")

                if next_url:
                    next_full = next_url if next_url.startswith("http") else f"https://amp-api-edge.music.apple.com{next_url}"
                    parsed = urllib.parse.urlsplit(next_full)
                    q_dict = dict(urllib.parse.parse_qsl(parsed.query))
                    q_dict["l"] = lang
                    q_dict["art[url]"] = "f"
                    q_dict["format[resources]"] = "map"
                    q_dict["platform"] = "web"
                    fetch_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(q_dict), ""))
                else:
                    fetch_url = ""

                pages_fetched += 1
            except Exception as e:
                print(f"[流派列表抓取中断] {e}")
                break

        if genres_out:
            self._index_genres(genres_out)
            await self._write_file_cache(cache_key, genres_out)
        else:
            self._genres_mem = []

        return genres_out

    async def get_genre_content(self, genre_id_or_name: str) -> dict:
        curator_id, fallback_name = await self.resolve_genre_target(genre_id_or_name)
        if not curator_id:
            if fallback_name:
                res = await self.search(fallback_name, limit=25, types="albums")
                return {
                    "curator_id": "",
                    "name": fallback_name,
                    "cover": "",
                    "description": "",
                    "albums": res.get("albums", []),
                    "videos": []
                }
            return {"curator_id": "", "name": "", "cover": "", "description": "", "albums": [], "videos": []}

        cache_key = f"{self.storefront}_{curator_id}"
        if cache_key in self.genre_content_cache:
            return self.genre_content_cache[cache_key]

        async def _fetch():
            if cache_key in self.genre_content_cache:
                return self.genre_content_cache[cache_key]

            sf = self.storefront
            lang = self._lang_param_for(sf).split(",")[0]
            client = self._get_http_client()
            curator_url = (
                f"https://amp-api.music.apple.com/v1/catalog/{sf}/apple-curators/{curator_id}"
                f"?art%5Burl%5D=c%2Cf&extend=editorialArtwork%2CseoDescription%2CseoTitle"
                f"&extend%5Bapple-curators%5D=plainEditorialNotes%2CplaylistCount"
                f"&extend%5Bcurators%5D=plainEditorialNotes%2CplaylistCount"
                f"&extend%5Balbums%5D=artistUrl"
                f"&fields%5Balbums%5D=artistName%2CartistUrl%2Cartwork%2CaudioTraits%2CcontentRating%2CeditorialArtwork%2CplainEditorialNotes%2CeditorialNotes%2CgenreNames%2CisSingle%2Cname%2CplayParams%2CreleaseDate%2Curl%2CtrackCount%2Cupc"
                f"&format%5Bresources%5D=map&include=grouping%2Cplaylists"
                f"&include%5Balbums%5D=artists%2Ccomposers"
                f"&include%5Bmusic-videos%5D=artists"
                f"&include%5Beditorial-elements%5D=children%2Ccontents%2Croom"
                f"&include%5Bsongs%5D=artists&l={lang}&omit%5Bresource%5D=autos&platform=web"
            )

            genre_meta = self._genre_id_to_meta.get(curator_id, {})
            genre_name = str(genre_meta.get("name") or fallback_name or "").strip()
            genre_cover = str(genre_meta.get("cover") or "").strip()
            genre_desc = str(genre_meta.get("description") or "").strip()

            albums_out = []
            videos_out = []
            seen_album_ids = set()
            seen_video_ids = set()
            incomplete_album_ids = []
            incomplete_video_ids = []
            spatial_album_ids = set()
            album_room_ids = []
            video_room_ids = []
            seen_album_rooms = set()
            seen_video_rooms = set()

            try:
                resp = await client.get(curator_url, headers=self.headers)
                if resp.status_code == 200:
                    payload = resp.json()
                    resources = payload.get("resources", {}) or {}
                    curators_map = resources.get("apple-curators", {}) or {}
                    curator_obj = curators_map.get(curator_id) or (next(iter(curators_map.values()), {}) if curators_map else {})
                    if isinstance(curator_obj, dict) and curator_obj.get("attributes"):
                        c_attr = curator_obj["attributes"]
                        if not genre_name:
                            genre_name = str(c_attr.get("shortName") or c_attr.get("name") or "").strip()
                        if not genre_cover:
                            genre_cover = self.format_artwork((c_attr.get("artwork") or {}).get("url", ""))
                        if not genre_desc:
                            c_notes = c_attr.get("plainEditorialNotes") or c_attr.get("editorialNotes") or {}
                            genre_desc = re.sub(r'<[^>]+>', '', str(c_notes.get("standard") or c_notes.get("short") or "")).strip()

                    albums_map = dict(resources.get("albums", {}) or {})
                    videos_map = dict(resources.get("music-videos", {}) or {})
                    artists_map = dict(resources.get("artists", {}) or {})
                    for al_obj in albums_map.values():
                        self._hydrate_item_artists(al_obj, artists_map)
                    for mv_obj in videos_map.values():
                        self._hydrate_item_artists(mv_obj, artists_map)
                    elements_map = resources.get("editorial-elements", {}) or {}
                    rooms_map = resources.get("rooms", {}) or {}

                    ordered_el_ids = []
                    default_el = elements_map.get("default")
                    if isinstance(default_el, dict):
                        for ch in (default_el.get("relationships", {}).get("children", {}).get("data") or []):
                            if isinstance(ch, dict) and ch.get("id"):
                                ordered_el_ids.append(str(ch["id"]))
                    for el_id in elements_map.keys():
                        el_id_str = str(el_id)
                        if el_id_str != "default" and el_id_str not in ordered_el_ids:
                            ordered_el_ids.append(el_id_str)

                    ordered_album_ids = []
                    ordered_video_ids = []

                    for el_id in ordered_el_ids:
                        el = elements_map.get(el_id)
                        if not isinstance(el, dict):
                            continue
                        attr = el.get("attributes", {}) or {}
                        rels = el.get("relationships", {}) or {}
                        el_title_lower = str(attr.get("name") or attr.get("title") or "").lower()
                        is_spatial_shelf = any(k in el_title_lower for k in ("空间音频", "atmos", "spatial"))

                        for ref in (rels.get("contents", {}).get("data") or []):
                            if not isinstance(ref, dict) or not ref.get("id"):
                                continue
                            ref_type = ref.get("type")
                            ref_id = str(ref["id"])
                            if ref_type == "albums":
                                ordered_album_ids.append(ref_id)
                                if is_spatial_shelf:
                                    spatial_album_ids.add(ref_id)
                            elif ref_type == "music-videos":
                                ordered_video_ids.append(ref_id)

                        res_types = attr.get("resourceTypes") or []
                        room_refs = rels.get("room", {}).get("data") or []
                        target_rid = str(room_refs[0].get("id")) if room_refs and isinstance(room_refs[0], dict) and room_refs[0].get("id") else ""
                        if not target_rid and el_id in rooms_map:
                            target_rid = el_id
                        if target_rid:
                            if "albums" in res_types and target_rid not in seen_album_rooms:
                                seen_album_rooms.add(target_rid)
                                album_room_ids.append((target_rid, is_spatial_shelf))
                            if "music-videos" in res_types and target_rid not in seen_video_rooms:
                                seen_video_rooms.add(target_rid)
                                video_room_ids.append(target_rid)

                    for rid, r_obj in rooms_map.items():
                        rid_str = str(rid)
                        if not isinstance(r_obj, dict):
                            continue
                        r_attr = r_obj.get("attributes", {}) or {}
                        r_types = r_attr.get("resourceTypes") or []
                        r_title_lower = str(r_attr.get("title") or r_attr.get("name") or "").lower()
                        is_spatial_room = any(k in r_title_lower for k in ("空间音频", "atmos", "spatial"))
                        if "albums" in r_types and rid_str not in seen_album_rooms:
                            seen_album_rooms.add(rid_str)
                            album_room_ids.append((rid_str, is_spatial_room))
                        if "music-videos" in r_types and rid_str not in seen_video_rooms:
                            seen_video_rooms.add(rid_str)
                            video_room_ids.append(rid_str)

                    for aid in ordered_album_ids:
                        if aid in seen_album_ids:
                            continue
                        seen_album_ids.add(aid)
                        al = albums_map.get(aid)
                        if al and al.get("attributes") and al["attributes"].get("name"):
                            albums_out.append(al)
                        else:
                            incomplete_album_ids.append(aid)

                    for aid, al in albums_map.items():
                        aid_str = str(aid)
                        if aid_str in seen_album_ids:
                            continue
                        if isinstance(al, dict) and al.get("attributes") and al["attributes"].get("name"):
                            seen_album_ids.add(aid_str)
                            albums_out.append(al)

                    for vid in ordered_video_ids:
                        if vid in seen_video_ids:
                            continue
                        seen_video_ids.add(vid)
                        mv = videos_map.get(vid)
                        if mv and mv.get("attributes") and mv["attributes"].get("name"):
                            self.music_video_cache[vid] = mv
                            videos_out.append(mv)
                        else:
                            incomplete_video_ids.append(vid)

                    for vid, mv in videos_map.items():
                        vid_str = str(vid)
                        if vid_str in seen_video_ids:
                            continue
                        if isinstance(mv, dict) and mv.get("attributes") and mv["attributes"].get("name"):
                            seen_video_ids.add(vid_str)
                            self.music_video_cache[vid_str] = mv
                            videos_out.append(mv)
            except Exception as e:
                print(f"[流派内容抓取异常] curator={curator_id}: {e}")

            async def fetch_sub_room(rid: str, res_kind: str, is_spatial: bool = False):
                r_items = []
                r_inc = []
                r_seen = set()
                r_urls = set()
                r_url = (
                    f"https://amp-api-edge.music.apple.com/v1/editorial/{sf}/rooms/{rid}"
                    f"?art%5Burl%5D=c%2Cf&extend%5Balbums%5D=artistUrl"
                    f"&fields%5Balbums%5D=artistName%2CartistUrl%2Cartwork%2CaudioTraits%2CcontentRating%2CeditorialArtwork%2CplainEditorialNotes%2CeditorialNotes%2CgenreNames%2CisSingle%2Cname%2CplayParams%2CreleaseDate%2Curl%2CtrackCount%2Cupc"
                    f"&format%5Bresources%5D=map&include%5Balbums%5D=artists%2Ccomposers"
                    f"&include%5Bmusic-videos%5D=artists"
                    f"&l={lang}&omit%5Bresource%3Aartists%5D=autos&platform=web"
                )
                pages = 0
                while r_url and pages < 5:
                    if r_url in r_urls:
                        break
                    r_urls.add(r_url)
                    try:
                        rr = await client.get(r_url, headers=self.headers)
                        if rr.status_code != 200:
                            break
                        rd = rr.json()
                        r_res = rd.get("resources", {}) or {}
                        r_artists_map = dict(r_res.get("artists", {}) or {})
                        rmap = dict(r_res.get(res_kind, {}) or {})
                        for r_obj_item in rmap.values():
                            self._hydrate_item_artists(r_obj_item, r_artists_map)
                        r_ord = []
                        c_rel = {}
                        if pages == 0:
                            r_obj = (rd.get("resources", {}).get("rooms", {}) or {}).get(rid, {})
                            c_rel = r_obj.get("relationships", {}).get("contents", {}) or {}
                            for ref in (c_rel.get("data") or []):
                                if isinstance(ref, dict) and ref.get("type") == res_kind and ref.get("id"):
                                    r_ord.append(str(ref["id"]))
                        for ref in (rd.get("data") or []):
                            if isinstance(ref, dict) and ref.get("type") == res_kind and ref.get("id"):
                                item_id = str(ref["id"])
                                r_ord.append(item_id)
                                if ref.get("attributes") and item_id not in rmap:
                                    rmap[item_id] = ref
                        for inc in (rd.get("included") or []):
                            if isinstance(inc, dict) and inc.get("type") == res_kind and inc.get("id") and inc.get("attributes"):
                                rmap.setdefault(str(inc["id"]), inc)
                        for item_id in r_ord:
                            if item_id in r_seen:
                                continue
                            r_seen.add(item_id)
                            obj = rmap.get(item_id)
                            if obj and obj.get("attributes") and obj["attributes"].get("name"):
                                r_items.append(obj)
                            else:
                                r_inc.append(item_id)
                        for item_id, obj in rmap.items():
                            item_s = str(item_id)
                            if item_s not in r_seen and isinstance(obj, dict) and obj.get("attributes") and obj["attributes"].get("name"):
                                r_seen.add(item_s)
                                r_items.append(obj)
                        nxt = (c_rel.get("next") or c_rel.get("links", {}).get("next", "")) if pages == 0 else (rd.get("next") or rd.get("links", {}).get("next", ""))
                        if nxt:
                            nxt_full = nxt if nxt.startswith("http") else f"https://amp-api-edge.music.apple.com{nxt}"
                            parsed = urllib.parse.urlsplit(nxt_full)
                            q_dict = dict(urllib.parse.parse_qsl(parsed.query))
                            q_dict["l"] = lang
                            q_dict["art[url]"] = "f"
                            q_dict["format[resources]"] = "map"
                            q_dict["platform"] = "web"
                            q_dict["extend[albums]"] = "artistUrl"
                            q_dict["include[albums]"] = "artists,composers"
                            q_dict["include[music-videos]"] = "artists"
                            r_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(q_dict), ""))
                        else:
                            r_url = ""
                        pages += 1
                    except Exception:
                        break
                return res_kind, is_spatial, r_items, r_inc

            sub_tasks = [fetch_sub_room(rid, "albums", is_sp) for rid, is_sp in album_room_ids]
            sub_tasks.extend(fetch_sub_room(rid, "music-videos", False) for rid in video_room_ids)

            if sub_tasks:
                sub_results = await asyncio.gather(*sub_tasks, return_exceptions=True)
                for sr in sub_results:
                    if isinstance(sr, Exception) or not isinstance(sr, tuple):
                        continue
                    res_kind, is_sp, r_items, r_inc = sr
                    if res_kind == "albums":
                        for al in r_items:
                            aid = str(al.get("id", ""))
                            if aid and is_sp:
                                spatial_album_ids.add(aid)
                            if aid and aid not in seen_album_ids:
                                seen_album_ids.add(aid)
                                albums_out.append(al)
                        for aid in r_inc:
                            if aid and is_sp:
                                spatial_album_ids.add(aid)
                            if aid and aid not in seen_album_ids:
                                seen_album_ids.add(aid)
                                incomplete_album_ids.append(aid)
                    else:
                        for mv in r_items:
                            vid = str(mv.get("id", ""))
                            if vid and vid not in seen_video_ids:
                                seen_video_ids.add(vid)
                                self.music_video_cache[vid] = mv
                                videos_out.append(mv)
                        for vid in r_inc:
                            if vid and vid not in seen_video_ids:
                                seen_video_ids.add(vid)
                                incomplete_video_ids.append(vid)

            if incomplete_album_ids:
                for i in range(0, len(incomplete_album_ids), 100):
                    chunk = incomplete_album_ids[i:i + 100]
                    batch_url = f"https://amp-api.music.apple.com/v1/catalog/{sf}/albums?ids={','.join(chunk)}&include=artists,composers&extend=editorialNotes&l={lang}"
                    try:
                        b_resp = await client.get(batch_url, headers=self.headers)
                        if b_resp.status_code == 200:
                            for al in (b_resp.json().get("data", []) or []):
                                if al.get("id") and al.get("attributes"):
                                    albums_out.append(al)
                    except Exception:
                        continue

            if incomplete_video_ids:
                for i in range(0, len(incomplete_video_ids), 50):
                    chunk = incomplete_video_ids[i:i + 50]
                    batch_url = f"https://amp-api.music.apple.com/v1/catalog/{sf}/music-videos?ids={','.join(chunk)}&include=artists&l={lang}"
                    try:
                        b_resp = await client.get(batch_url, headers=self.headers)
                        if b_resp.status_code == 200:
                            for mv in (b_resp.json().get("data", []) or []):
                                vid = str(mv.get("id", ""))
                                if vid and mv.get("attributes"):
                                    self.music_video_cache[vid] = mv
                                    videos_out.append(mv)
                    except Exception:
                        continue

            missing_traits_map = {
                str(al.get("id")): al
                for al in albums_out
                if al.get("id") and not al.get("attributes", {}).get("audioTraits")
            }
            if missing_traits_map:
                missing_ids = list(missing_traits_map.keys())
                for i in range(0, len(missing_ids), 50):
                    chunk = missing_ids[i:i + 50]
                    batch_url = f"https://amp-api.music.apple.com/v1/catalog/{sf}/albums?ids={','.join(chunk)}&l={lang}"
                    try:
                        b_resp = await client.get(batch_url, headers=self.headers)
                        if b_resp.status_code == 200:
                            for item in (b_resp.json().get("data", []) or []):
                                aid = str(item.get("id", ""))
                                if aid in missing_traits_map:
                                    item_attr = item.get("attributes", {})
                                    target_attr = missing_traits_map[aid].setdefault("attributes", {})
                                    if item_attr.get("audioTraits"):
                                        target_attr["audioTraits"] = item_attr["audioTraits"]
                                    if item_attr.get("contentRating") and not target_attr.get("contentRating"):
                                        target_attr["contentRating"] = item_attr["contentRating"]
                                    if item_attr.get("genreNames") and not target_attr.get("genreNames"):
                                        target_attr["genreNames"] = item_attr["genreNames"]
                    except Exception:
                        continue

            for al in albums_out:
                aid = str(al.get("id", ""))
                attr = al.setdefault("attributes", {})
                if not attr.get("editorialNotes") and attr.get("plainEditorialNotes"):
                    attr["editorialNotes"] = attr["plainEditorialNotes"]
                if aid in spatial_album_ids:
                    traits = list(attr.get("audioTraits") or [])
                    if not any("atmos" in str(t).lower() or "spatial" in str(t).lower() for t in traits):
                        traits.append("atmos")
                    attr["audioTraits"] = traits
                artwork = attr.get("artwork")
                if not artwork or not isinstance(artwork, dict) or not artwork.get("url"):
                    ed_art = attr.get("editorialArtwork", {})
                    found_cover = False
                    for _, v in ed_art.items():
                        if isinstance(v, dict) and v.get("url"):
                            attr["artwork"] = v
                            found_cover = True
                            break
                    if not found_cover:
                        attr["artwork"] = {"url": ""}

            result = {
                "curator_id": curator_id,
                "name": genre_name,
                "cover": genre_cover,
                "description": genre_desc,
                "albums": albums_out,
                "videos": videos_out
            }
            if albums_out or videos_out:
                self.genre_content_cache[cache_key] = result
            return result

        return await self._dedupe(f"genre_content_{cache_key}", _fetch)

    async def get_genre_albums(self, genre_id_or_name: str) -> list:
        content = await self.get_genre_content(genre_id_or_name)
        return content.get("albums", [])

    async def get_genre_songs(self, genre_id_or_name: str, limit: int = 50) -> list:
        curator_id, fallback_name = await self.resolve_genre_target(genre_id_or_name)
        if not curator_id:
            if fallback_name:
                res = await self.search(fallback_name, limit=min(limit, 25), types="songs")
                return res.get("songs", [])
            return []

        cache_key = f"{self.storefront}_{curator_id}"
        if cache_key in self.genre_songs_cache:
            return self.genre_songs_cache[cache_key][:limit]

        async def _fetch():
            if cache_key in self.genre_songs_cache:
                return self.genre_songs_cache[cache_key]

            sf = self.storefront
            lang = self._lang_param_for(sf).split(",")[0]
            client = self._get_http_client()
            curator_url = (
                f"https://amp-api.music.apple.com/v1/catalog/{sf}/apple-curators/{curator_id}"
                f"?format%5Bresources%5D=map&include=grouping%2Cplaylists"
                f"&include%5Beditorial-elements%5D=children%2Ccontents"
                f"&include%5Bsongs%5D=artists,albums,composers&l={lang}&platform=web"
            )

            songs_out = []
            seen_ids = set()
            playlist_ids = []

            try:
                resp = await client.get(curator_url, headers=self.headers)
                if resp.status_code == 200:
                    resources = resp.json().get("resources", {}) or {}
                    songs_map = resources.get("songs", {}) or {}
                    for sid, s in songs_map.items():
                        sid_str = str(sid)
                        if sid_str not in seen_ids and isinstance(s, dict) and s.get("attributes"):
                            seen_ids.add(sid_str)
                            songs_out.append(s)
                    playlists_map = resources.get("playlists", {}) or {}
                    playlist_ids = [str(pid) for pid in playlists_map.keys() if pid][:2]
            except Exception:
                pass

            if len(songs_out) < 50 and playlist_ids:
                for pid in playlist_ids:
                    tr_url = f"https://amp-api.music.apple.com/v1/catalog/{sf}/playlists/{pid}/tracks"
                    try:
                        tr_resp = await client.get(
                            tr_url,
                            headers=self.headers,
                            params={"limit": "50", "include": "artists,albums,composers", "l": lang}
                        )
                        if tr_resp.status_code == 200:
                            for s in (tr_resp.json().get("data", []) or []):
                                sid = str(s.get("id", ""))
                                if sid and sid not in seen_ids and s.get("type") == "songs" and s.get("attributes"):
                                    seen_ids.add(sid)
                                    songs_out.append(s)
                    except Exception:
                        continue

            if songs_out:
                self.genre_songs_cache[cache_key] = songs_out
            return songs_out

        res_songs = await self._dedupe(f"genre_songs_{cache_key}", _fetch)
        return res_songs[:limit]

    def _parse_songs(self, data: List[dict]) -> List[dict]:
        import hashlib
        results = []
        for item in data:
            attr = item.get("attributes", {})
            song = {
                "id": item.get("id"),
                "name": attr.get("name"),
                "artist": attr.get("artistName"),
                "album": attr.get("albumName"),
                "coverArt": self._format_artwork(attr.get("artwork", {}).get("url", "")),
                "duration": int(attr.get("durationInMillis", 0) // 1000),
                "trackNumber": attr.get("trackNumber"),
                "discNumber": attr.get("discNumber"),
                "releaseDate": attr.get("releaseDate")
            }
            
            if "hi-res-lossless" in attr.get("audioTraits", []):
                song["isHiRes"] = True
                song["hires"] = True
                
            if attr.get("contentRating") == "explicit":
                song["explicit"] = True
                song["rtng"] = 1
                song["parentalWarning"] = True
                song["explicitStatus"] = "e"
                song["explicitstatus"] = "e"
                
            genre_names = attr.get("genreNames")
            if not genre_names:
                genre_names = ["Apple Music"]
                
            song["genre"] = genre_names[0]
            song["genres"] = [{"id": self.resolve_genre_id(g), "name": g} for g in genre_names]
            song["tags"] = {
                "disctotal": [str(attr.get("discNumber", 1))],
                "genre": genre_names
            }
                
            work_name = attr.get("workName")
            composer_name = attr.get("composerName")
            
            if work_name and composer_name:
                song["work"] = f"{work_name} ({composer_name})"
            elif work_name:
                song["work"] = work_name
                
            if composer_name:
                song["composer"] = composer_name
            if attr.get("movementName"):
                song["movement"] = attr.get("movementName")
            if attr.get("isrc"):
                song["isrc"] = attr.get("isrc")
            if attr.get("upc"):
                song["upc"] = attr.get("upc")
                
            results.append(song)
        return results

    def _parse_albums(self, data: List[dict]) -> List[dict]:
        import hashlib
        results = []
        for item in data:
            attr = item.get("attributes", {})
            album = {
                "id": item.get("id"),
                "name": attr.get("name"),
                "artist": attr.get("artistName"),
                "coverArt": self._format_artwork(attr.get("artwork", {}).get("url", "")),
                "year": attr.get("releaseDate", "")[:4],
                "trackCount": attr.get("trackCount")
            }
            
            if "hi-res-lossless" in attr.get("audioTraits", []):
                album["isHiRes"] = True
                album["hires"] = True
                
            if attr.get("contentRating") == "explicit":
                album["explicit"] = True
                album["rtng"] = 1
                album["parentalWarning"] = True
                album["explicitStatus"] = "e"
                album["explicitstatus"] = "e"
                
            genre_names = attr.get("genreNames")
            if not genre_names:
                genre_names = ["Apple Music"]
                
            album["genre"] = genre_names[0]
            album["genres"] = [{"id": self.resolve_genre_id(g), "name": g} for g in genre_names]
            album["tags"] = {
                "disctotal": ["1"],
                "genre": genre_names
            }
                
            results.append(album)
        return results

    def _parse_artists(self, data: List[dict]) -> List[dict]:
        results = []
        for item in data:
            attr = item.get("attributes", {})
            results.append({
                "id": item.get("id"),
                "name": attr.get("name"),
                "coverArt": self._format_artwork(attr.get("artwork", {}).get("url", "")),
                "genre": attr.get("genreNames", [""])[0]
            })
        return results

    def _convert_time(self, time_str: str) -> str:
        secs = self._parse_time_seconds(time_str)
        if secs is not None:
            return self._format_line_time(secs)
        return "[00:00.00]"

try:
    from cryptography.hazmat.primitives.ciphers import Cipher as _AesCipher, algorithms as _AesAlgorithms, modes as _AesModes
    _AES_BACKEND = "cryptography"
except Exception:
    _AesCipher = None
    _AesAlgorithms = None
    _AesModes = None
    try:
        from Crypto.Cipher import AES as _PyCryptoAES
        _AES_BACKEND = "pycryptodome"
    except Exception:
        _PyCryptoAES = None
        _AES_BACKEND = ""


def _aes_cbc_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    if _AES_BACKEND == "cryptography":
        dec = _AesCipher(_AesAlgorithms.AES(key), _AesModes.CBC(iv)).decryptor()
        return dec.update(data) + dec.finalize()
    if _AES_BACKEND == "pycryptodome":
        return _PyCryptoAES.new(key, _PyCryptoAES.MODE_CBC, iv).decrypt(data)
    raise RuntimeError("缺少 cryptography 或 pycryptodome，无法执行 AES-128-CBC 解密")


def _iter_mp4_boxes(mv: memoryview, start: int, end: int):
    pos = start
    while pos + 8 <= end:
        size = struct.unpack_from(">I", mv, pos)[0]
        box_type = bytes(mv[pos + 4:pos + 8])
        hdr = 8
        if size == 1:
            if pos + 16 > end:
                break
            size = struct.unpack_from(">Q", mv, pos + 8)[0]
            hdr = 16
        elif size == 0:
            size = end - pos
        if size < hdr or pos + size > end:
            break
        yield box_type, pos, pos + hdr, pos + size
        pos += size


def _parse_senc_box(mv: memoryview, c_start: int, c_end: int, default_iv: bytes):
    if c_start + 8 > c_end:
        return None
    flags = int.from_bytes(mv[c_start + 1:c_start + 4], "big")
    sample_count = struct.unpack_from(">I", mv, c_start + 4)[0]
    if sample_count == 0:
        return []
    body_start = c_start + 8
    if not (flags & 0x02):
        rem = c_end - body_start
        if rem == sample_count * 16:
            return [(bytes(mv[body_start + i * 16:body_start + (i + 1) * 16]), None) for i in range(sample_count)]
        if rem == sample_count * 8:
            return [(bytes(mv[body_start + i * 8:body_start + (i + 1) * 8]) + b"\x00" * 8, None) for i in range(sample_count)]
        return [(default_iv, None)] * sample_count
    for iv_len in (0, 16, 8):
        p = body_start
        entries = []
        ok = True
        for _ in range(sample_count):
            if p + iv_len + 2 > c_end:
                ok = False
                break
            if iv_len == 16:
                s_iv = bytes(mv[p:p + 16])
            elif iv_len == 8:
                s_iv = bytes(mv[p:p + 8]) + b"\x00" * 8
            else:
                s_iv = default_iv
            p += iv_len
            sub_cnt = struct.unpack_from(">H", mv, p)[0]
            p += 2
            if p + sub_cnt * 6 > c_end:
                ok = False
                break
            subs = []
            for _ in range(sub_cnt):
                clear_len, enc_len = struct.unpack_from(">HI", mv, p)
                p += 6
                subs.append((clear_len, enc_len))
            entries.append((s_iv, subs))
        if ok and p == c_end:
            return entries
    return None


def _patch_sample_entry_in_place(mv: memoryview, ebtype: bytes, ebstart: int, ecstart: int, ebend: int):
    if ebtype == b"encv":
        child_offset = 78
    else:
        child_offset = 28
        if ecstart + 10 <= ebend:
            ver = struct.unpack_from(">H", mv, ecstart + 8)[0]
            if ver == 1:
                child_offset = 44
            elif ver == 2:
                child_offset = 64

    orig_fmt = None
    for ctype, cbstart, ccstart, cbend in _iter_mp4_boxes(mv, ecstart + child_offset, ebend):
        if ctype == b"sinf":
            for stype, _, scstart, sbend in _iter_mp4_boxes(mv, ccstart, cbend):
                if stype == b"frma" and scstart + 4 <= sbend:
                    orig_fmt = bytes(mv[scstart:scstart + 4])
                    break
            mv[cbstart + 4:cbstart + 8] = b"free"

    if orig_fmt:
        mv[ebstart + 4:ebstart + 8] = orig_fmt


def _patch_init_container_in_place(mv: memoryview, start: int, end: int):
    for btype, bstart, cstart, bend in _iter_mp4_boxes(mv, start, end):
        if btype == b"pssh":
            mv[bstart + 4:bstart + 8] = b"free"
        elif btype == b"stsd" and cstart + 8 <= bend:
            entry_count = struct.unpack_from(">I", mv, cstart + 4)[0]
            seen = 0
            for ebtype, ebstart, ecstart, ebend in _iter_mp4_boxes(mv, cstart + 8, bend):
                if ebtype in (b"enca", b"encv"):
                    _patch_sample_entry_in_place(mv, ebtype, ebstart, ecstart, ebend)
                seen += 1
                if seen >= entry_count:
                    break
        elif btype in (b"moov", b"trak", b"mdia", b"minf", b"stbl"):
            _patch_init_container_in_place(mv, cstart, bend)


def _patch_init_mp4(raw_init: bytes) -> bytes:
    data = bytearray(raw_init)
    mv = memoryview(data)
    _patch_init_container_in_place(mv, 0, len(data))
    mv.release()
    return bytes(data)


def _extract_tenc_info(raw_init: bytes) -> dict:
    info = {"crypt_blocks": 0, "skip_blocks": 0, "constant_iv": None}
    mv = memoryview(raw_init)

    def _walk(start: int, end: int):
        for btype, _, cstart, bend in _iter_mp4_boxes(mv, start, end):
            if btype == b"stsd" and cstart + 8 <= bend:
                for ebtype, _, ecstart, ebend in _iter_mp4_boxes(mv, cstart + 8, bend):
                    if ebtype in (b"enca", b"encv"):
                        if ebtype == b"encv":
                            child_off = 78
                        else:
                            child_off = 28
                            if ecstart + 10 <= ebend:
                                ver = struct.unpack_from(">H", mv, ecstart + 8)[0]
                                if ver == 1:
                                    child_off = 44
                                elif ver == 2:
                                    child_off = 64
                        _walk(ecstart + child_off, ebend)
            elif btype == b"tenc" and cstart + 24 <= bend:
                version = mv[cstart]
                if version >= 1:
                    pattern = mv[cstart + 5]
                    info["crypt_blocks"] = (pattern >> 4) & 0x0F
                    info["skip_blocks"] = pattern & 0x0F
                per_sample_iv_size = mv[cstart + 7]
                if per_sample_iv_size == 0 and cstart + 25 <= bend:
                    const_iv_size = mv[cstart + 24]
                    if const_iv_size == 16 and cstart + 41 <= bend:
                        info["constant_iv"] = bytes(mv[cstart + 25:cstart + 41])
                    elif const_iv_size == 8 and cstart + 33 <= bend:
                        info["constant_iv"] = bytes(mv[cstart + 25:cstart + 33]) + b"\x00" * 8
                return
            elif btype in (b"moov", b"trak", b"mdia", b"minf", b"stbl", b"sinf", b"schi"):
                _walk(cstart, bend)

    _walk(0, len(raw_init))
    mv.release()
    return info


def _aes_cbc_decrypt_pattern(key: bytes, iv: bytes, data: bytes, crypt_blocks: int, skip_blocks: int) -> bytes:
    n = len(data)
    if n < 16:
        return data
    if crypt_blocks <= 0 or skip_blocks <= 0:
        blk = (n // 16) * 16
        if blk == n:
            return _aes_cbc_decrypt(key, iv, data)
        return _aes_cbc_decrypt(key, iv, data[:blk]) + data[blk:]

    out = bytearray(data)
    crypt_len = crypt_blocks * 16
    skip_len = skip_blocks * 16
    cur_iv = iv
    pos = 0
    while pos + 16 <= n:
        avail = ((n - pos) // 16) * 16
        chunk_len = min(crypt_len, avail)
        enc_slice = data[pos:pos + chunk_len]
        out[pos:pos + chunk_len] = _aes_cbc_decrypt(key, cur_iv, enc_slice)
        cur_iv = enc_slice[-16:]
        pos += chunk_len + skip_len
    return bytes(out)


def _decrypt_fmp4_cbcs(raw_seg: bytes, key: bytes, iv: bytes, crypt_blocks: int = 0, skip_blocks: int = 0, default_constant_iv: Optional[bytes] = None) -> bytes:
    effective_iv = iv if (iv and len(iv) == 16) else (default_constant_iv or bytes(16))
    data = bytearray(raw_seg)
    mv = memoryview(data)
    pending_trafs = []
    for btype, bstart, cstart, bend in _iter_mp4_boxes(mv, 0, len(data)):
        if btype == b"moof":
            pending_trafs = []
            for mtype, _, mcstart, mbend in _iter_mp4_boxes(mv, cstart, bend):
                if mtype != b"traf":
                    continue
                default_sample_size = 0
                truns = []
                senc_entries = None
                enc_box_starts = []
                for ttype, tbstart, tcstart, tbend in _iter_mp4_boxes(mv, mcstart, mbend):
                    if ttype == b"tfhd" and tcstart + 8 <= tbend:
                        flags = int.from_bytes(mv[tcstart + 1:tcstart + 4], "big")
                        p = tcstart + 8
                        if flags & 0x000001:
                            p += 8
                        if flags & 0x000002:
                            p += 4
                        if flags & 0x000008:
                            p += 4
                        if (flags & 0x000010) and p + 4 <= tbend:
                            default_sample_size = struct.unpack_from(">I", mv, p)[0]
                    elif ttype == b"trun" and tcstart + 8 <= tbend:
                        flags = int.from_bytes(mv[tcstart + 1:tcstart + 4], "big")
                        sample_count = struct.unpack_from(">I", mv, tcstart + 4)[0]
                        p = tcstart + 8
                        data_offset = None
                        if (flags & 0x000001) and p + 4 <= tbend:
                            data_offset = struct.unpack_from(">i", mv, p)[0]
                            p += 4
                        if flags & 0x000004:
                            p += 4
                        has_dur = bool(flags & 0x000100)
                        has_size = bool(flags & 0x000200)
                        has_flags = bool(flags & 0x000400)
                        has_cto = bool(flags & 0x000800)
                        sizes = []
                        for _ in range(sample_count):
                            if has_dur:
                                p += 4
                            if has_size and p + 4 <= tbend:
                                sz = struct.unpack_from(">I", mv, p)[0]
                                p += 4
                            else:
                                sz = None
                            if has_flags:
                                p += 4
                            if has_cto:
                                p += 4
                            sizes.append(sz)
                        truns.append((data_offset, sizes))
                    elif ttype == b"senc":
                        senc_entries = _parse_senc_box(mv, tcstart, tbend, effective_iv)
                        enc_box_starts.append(tbstart)
                    elif ttype in (b"saiz", b"saio"):
                        enc_box_starts.append(tbstart)
                    elif ttype == b"uuid" and tcstart + 16 <= tbend and bytes(mv[tcstart:tcstart + 4]) == b"\xa2\x39\x4f\x52":
                        senc_entries = _parse_senc_box(mv, tcstart + 16, tbend, effective_iv)
                        enc_box_starts.append(tbstart)
                for eb_start in enc_box_starts:
                    mv[eb_start + 4:eb_start + 8] = b"free"
                pending_trafs.append((bstart, default_sample_size, truns, senc_entries))
        elif btype == b"mdat" and pending_trafs:
            cursor = cstart
            for moof_start, default_sample_size, truns, senc_entries in pending_trafs:
                senc_idx = 0
                for data_offset, sizes in truns:
                    if data_offset is not None and cstart <= moof_start + data_offset <= bend:
                        pos = moof_start + data_offset
                    else:
                        pos = cursor
                    for raw_sz in sizes:
                        sz = default_sample_size if raw_sz is None else raw_sz
                        if sz <= 0 or pos + sz > bend:
                            pos += max(sz, 0)
                            senc_idx += 1
                            continue
                        if senc_entries is not None and senc_idx < len(senc_entries):
                            s_iv, subs = senc_entries[senc_idx]
                        else:
                            s_iv, subs = effective_iv, None
                        if subs:
                            sp = pos
                            for clear_len, enc_len in subs:
                                sp += clear_len
                                if enc_len >= 16 and sp + enc_len <= pos + sz:
                                    mv[sp:sp + enc_len] = _aes_cbc_decrypt_pattern(key, s_iv, bytes(mv[sp:sp + enc_len]), crypt_blocks, skip_blocks)
                                sp += enc_len
                        else:
                            if sz >= 16:
                                mv[pos:pos + sz] = _aes_cbc_decrypt_pattern(key, s_iv, bytes(mv[pos:pos + sz]), crypt_blocks, skip_blocks)
                        pos += sz
                        senc_idx += 1
                    cursor = pos
            pending_trafs = []
    mv.release()
    return bytes(data)


class AppleStreamEngine:
    def __init__(self, api: AppleMusicAPI):
        self.api = api
        self.track_cache = TTLCache(maxsize=256, ttl=600)
        self.template_cache = TTLCache(maxsize=512, ttl=1800)
        self.init_cache = LRUCache(maxsize=256)
        self.init_tenc_cache = LRUCache(maxsize=256)
        self.mv_meta_cache = TTLCache(maxsize=128, ttl=600)
        self.mv_track_cache = TTLCache(maxsize=128, ttl=600)
        self.mv_session_cache = TTLCache(maxsize=64, ttl=600)
        self.mv_key_cache = TTLCache(maxsize=512, ttl=1800)
        self.mv_seg_cache = TTLCache(maxsize=256, ttl=300)
        self._mv_session_inflight: Dict[str, asyncio.Task] = {}
        self._mv_seg_inflight: Dict[str, asyncio.Task] = {}
        self._mv_prefetch_sem = asyncio.Semaphore(10)
        self._mv_http_client: Optional[httpx.AsyncClient] = None
        self.audio_seg_cache = TTLCache(maxsize=160, ttl=180)
        self._audio_seg_inflight: Dict[str, asyncio.Task] = {}
        self._audio_prefetch_sem = asyncio.Semaphore(8)
        self._audio_http_client: Optional[httpx.AsyncClient] = None
        self.audio_metrics_cache = LRUCache(maxsize=4096)
        self.mv_metrics_cache = LRUCache(maxsize=2048)
        self.key_db_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fairplay_keys.db")
        self.key_db_lock = threading.Lock()
        self.key_fetch_lock = threading.Lock()
        self.key1_lock = threading.Lock()
        self.key1_cache = {}
        self.aes_key_cache = LRUCache(maxsize=2048)
        self._init_key_db()
        if WRAPPER_DEVICE_ID:
            try:
                self._get_or_derive_key1(WRAPPER_DEVICE_ID)
            except Exception:
                pass

    def _init_key_db(self):
        with self.key_db_lock:
            self._key_db_conn = sqlite3.connect(self.key_db_path, check_same_thread=False)
            self._key_db_conn.execute("PRAGMA journal_mode=WAL")
            self._key_db_conn.execute("PRAGMA synchronous=NORMAL")
            self._key_db_conn.execute(
                "CREATE TABLE IF NOT EXISTS fairplay_keys ("
                "key_uri TEXT PRIMARY KEY, "
                "adam_id TEXT, "
                "key_hex TEXT NOT NULL, "
                "iv_hex TEXT NOT NULL, "
                "device_id TEXT, "
                "updated_at REAL NOT NULL)"
            )
            self._key_db_conn.commit()

    def _load_aes_key_from_db(self, key_uri: str):
        with self.key_db_lock:
            row = self._key_db_conn.execute(
                "SELECT key_hex, iv_hex FROM fairplay_keys WHERE key_uri = ?",
                (key_uri,)
            ).fetchone()
            if row and row[0]:
                return bytes.fromhex(row[0]), (bytes.fromhex(row[1]) if row[1] else b"")
        return None

    def _save_aes_key_to_db(self, adam_id: str, key_uri: str, key_bytes: bytes, iv_bytes: bytes, device_id: str = ""):
        with self.key_db_lock:
            try:
                self._key_db_conn.execute(
                    "INSERT OR REPLACE INTO fairplay_keys (key_uri, adam_id, key_hex, iv_hex, device_id, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (key_uri, str(adam_id), key_bytes.hex(), (iv_bytes.hex() if iv_bytes else ""), str(device_id), time.time())
                )
                self._key_db_conn.commit()
                print(f"💾 [KEY DB] 已写入 fairplay_keys.db | adam_id={adam_id}, source={device_id or 'fairplay'}, uri={key_uri[:64]}")
            except Exception as e:
                print(f"⚠️ [KEY DB] 写入 fairplay_keys.db 失败 (adam_id={adam_id}): {e}")

    def _get_or_derive_key1(self, device_id: str) -> bytes:
        did = str(device_id or WRAPPER_DEVICE_ID or "").strip()
        if not did:
            raise RuntimeError("缺少 device_id，无法派生 Rinha KEY1")
        cached = self.key1_cache.get(did)
        if cached is not None:
            return cached
        with self.key1_lock:
            cached = self.key1_cache.get(did)
            if cached is not None:
                return cached
            from rinha.unwrap import DeviceIdentity, derive_key1
            if hasattr(DeviceIdentity, "load"):
                identity = DeviceIdentity.load(device_id=did)
            else:
                identity = DeviceIdentity(device_id=did)
            key1 = derive_key1(identity)
            self.key1_cache[did] = key1
            return key1

    def _extract_with_rinha(self, content_key: str, device_id: str):
        from rinha.extract import extract
        key1 = self._get_or_derive_key1(device_id)
        raw_ck = base64.b64decode(content_key) if isinstance(content_key, str) else content_key
        res = extract(raw_ck, key1=key1)
        if hasattr(res, "key") and hasattr(res, "iv"):
            return bytes(res.key), bytes(res.iv)
        if isinstance(res, dict):
            return bytes(res["key"]), bytes(res["iv"])
        return bytes(res[0]), bytes(res[1])

    @staticmethod
    def _decode_16bytes(val):
        if not val:
            return None
        if isinstance(val, (bytes, bytearray)):
            return bytes(val) if len(val) == 16 else None
        s = str(val).strip()
        if s.lower().startswith("0x"):
            s = s[2:]
        if re.fullmatch(r"[0-9a-fA-F]{32}", s):
            return bytes.fromhex(s)
        try:
            padded = s + "=" * ((4 - len(s) % 4) % 4)
            b = base64.b64decode(padded)
            if len(b) == 16:
                return b
        except Exception:
            pass
        return None

    def _parse_key_payload(self, raw_text: str, adam_id: str, fallback_iv: Optional[bytes] = None):
        if not raw_text:
            return None, ""
        text = str(raw_text).strip()
        try:
            payload = json.loads(text)
        except Exception:
            direct_key = self._decode_16bytes(text)
            if direct_key and fallback_iv and len(fallback_iv) == 16:
                return (direct_key, fallback_iv), ""
            return None, ""

        if not isinstance(payload, dict):
            return None, ""

        nested = payload.get("data")
        sources = [payload]
        if isinstance(nested, dict):
            sources.insert(0, nested)

        device_id = ""
        for src in sources:
            did = str(
                src.get("device_id")
                or src.get("deviceId")
                or src.get("deviceID")
                or src.get("guid")
                or ""
            ).strip()
            if did:
                device_id = did
                break
        if not device_id:
            device_id = WRAPPER_DEVICE_ID
        if not device_id:
            tok_data = self.api._fetch_tokens_from_wrapper()
            if isinstance(tok_data, dict):
                device_id = str(
                    tok_data.get("device_id")
                    or tok_data.get("deviceId")
                    or tok_data.get("deviceID")
                    or tok_data.get("guid")
                    or ""
                ).strip()

        key_fields = ("aesKey", "aes_key", "key", "keyHex", "key_hex", "decryptionKey", "decryption_key")
        iv_fields = ("aesIv", "aes_iv", "iv", "ivHex", "iv_hex", "defaultIv", "default_iv")
        for src in sources:
            raw_k = next((src.get(k) for k in key_fields if src.get(k)), None)
            raw_iv = next((src.get(k) for k in iv_fields if src.get(k)), None)
            key_bytes = self._decode_16bytes(raw_k)
            iv_bytes = self._decode_16bytes(raw_iv) or (fallback_iv if fallback_iv and len(fallback_iv) == 16 else b"")
            if key_bytes:
                return (key_bytes, iv_bytes), device_id

        content_key = None
        for src in sources:
            for ck_field in ("contentKey", "content_key", "ckc", "ck", "license"):
                if src.get(ck_field):
                    content_key = src.get(ck_field)
                    break
            if content_key:
                break
            sr = src.get("streaming-response")
            if isinstance(sr, dict):
                skeys = sr.get("streaming-keys") or []
                if isinstance(skeys, list):
                    for item in skeys:
                        if isinstance(item, dict):
                            ck_val = item.get("license") or item.get("contentKey") or item.get("ckc")
                            if ck_val:
                                content_key = ck_val
                                break
            if content_key:
                break

        if not content_key:
            return None, device_id

        try:
            key_bytes, iv_bytes = self._extract_with_rinha(content_key, device_id)
            return (key_bytes, iv_bytes), device_id
        except Exception as e:
            print(f"⚠️ [Rinha WARN] 解包 contentKey 失败 (ID={adam_id}): {e}")
            return None, device_id

    def get_aes_key(self, adam_id: str, skd_uri: str, force_refresh: bool = False, fallback_iv: Optional[bytes] = None, fallback_song_id: str = ""):
        if not skd_uri:
            return None
        if skd_uri == FIXED_KEY_URI or self.is_fake_skd(skd_uri):
            from rinha.constants import PREFETCH_KEY, PREFETCH_IV
            return bytes(PREFETCH_KEY), bytes(PREFETCH_IV)

        if not force_refresh:
            cached = self.aes_key_cache.get(skd_uri)
            if cached is not None:
                return cached
            db_pair = self._load_aes_key_from_db(skd_uri)
            if db_pair is not None:
                self.aes_key_cache[skd_uri] = db_pair
                return db_pair

        with self.key_fetch_lock:
            if not force_refresh:
                cached = self.aes_key_cache.get(skd_uri)
                if cached is not None:
                    return cached
                db_pair = self._load_aes_key_from_db(skd_uri)
                if db_pair is not None:
                    self.aes_key_cache[skd_uri] = db_pair
                    return db_pair

            candidate_ids = []
            if adam_id:
                candidate_ids.append(str(adam_id))
            m_pid = re.search(r"/[pP](\d+)/", skd_uri)
            if m_pid and m_pid.group(1) != "000000000" and m_pid.group(1) not in candidate_ids:
                candidate_ids.append(m_pid.group(1))
            if fallback_song_id and str(fallback_song_id) not in candidate_ids:
                candidate_ids.append(str(fallback_song_id))

            last_raw = ""
            for idx, cid in enumerate(candidate_ids):
                try:
                    raw_text = self.fetch_key_from_wrapper(cid, skd_uri, force_refresh=force_refresh or idx > 0)
                except Exception as e:
                    if idx + 1 == len(candidate_ids):
                        print(f"⚠️ [KEY WARN] Wrapper 获取密钥失败 (ID={cid}, uri={skd_uri}): {e}")
                    continue
                last_raw = raw_text
                pair, device_id = self._parse_key_payload(raw_text, cid, fallback_iv=fallback_iv)
                if pair is not None:
                    key_bytes, iv_bytes = pair
                    self.aes_key_cache[skd_uri] = pair
                    self._save_aes_key_to_db(cid, skd_uri, key_bytes, iv_bytes, device_id)
                    return pair
                self.template_cache.pop(f"{cid}_{skd_uri}", None)

            if last_raw:
                print(f"⚠️ [KEY WARN] 未能从 Wrapper 响应提取密钥 (ID={adam_id}, uri={skd_uri}): {str(last_raw)[:200]}")
            return None

    def is_track_atmos(self, song_id: str) -> bool:
        sid = str(song_id or "").strip()
        if sid:
            pref_key = f"{sid}_{STREAM_QUALITY}"
            if pref_key in self.track_cache:
                codecs = str((self.track_cache[pref_key] or {}).get("codecs", "")).lower()
                if codecs:
                    return codecs in ("ec-3", "ec3", "ac-4")
            prefix = f"{sid}_"
            for key, info in reversed(list(self.track_cache.items())):
                if key == sid or key.startswith(prefix) or key.startswith(f"mv_{prefix}"):
                    codecs = str((info or {}).get("codecs", "")).lower()
                    if codecs:
                        return codecs in ("ec-3", "ec3", "ac-4")
        return STREAM_QUALITY == "atmos"

    @staticmethod
    def is_fake_skd(skd_str: str):
        if not skd_str:
            return True
        u = skd_str.strip().upper()
        return u == FIXED_KEY_URI.upper() or "P000000" in u

    def check_m3u8_from_wrapper(self, adam_id: str):
        adam_str = str(adam_id).strip()
        if not adam_str:
            return ""
        try:
            resp = requests.get(f"{WRAPPER_URL}/m3u8", params={"adamId": adam_str}, timeout=30.0)
            if resp.status_code == 200:
                payload = resp.json()
                if isinstance(payload, dict) and payload.get("code", 0) == 0:
                    data = payload.get("data", payload)
                    m3u8 = data.get("m3u8", "") if isinstance(data, dict) else ""
                    if m3u8 and ".m3u8" in str(m3u8):
                        return str(m3u8).strip()
        except Exception as e:
            print(f"⚠️ [M3U8 WARN] Wrapper HTTP /m3u8 请求异常 (ID={adam_id}): {e}")
        return ""

    @staticmethod
    def _response_has_key_material(res_text: str) -> bool:
        if not res_text:
            return False
        try:
            obj = json.loads(res_text)
        except Exception:
            return bool(str(res_text).strip())
        if not isinstance(obj, dict):
            return False
        targets = [obj]
        if isinstance(obj.get("data"), dict):
            targets.append(obj["data"])
        for t in targets:
            for k in ("aesKey", "aes_key", "key", "keyHex", "key_hex", "decryptionKey", "decryption_key", "contentKey", "content_key", "ckc", "ck", "license"):
                if t.get(k):
                    return True
            sr = t.get("streaming-response")
            if isinstance(sr, dict) and sr.get("streaming-keys"):
                return True
        return False

    def fetch_key_from_wrapper(self, adam_id: str, skd_uri: str, force_refresh: bool = False):
        cache_key = f"{adam_id}_{skd_uri}"
        if not force_refresh and cache_key in self.template_cache:
            return self.template_cache[cache_key]

        def _normalize_body(body_text: str):
            text = body_text.strip()
            if not text:
                return 502, "empty response"
            try:
                data = json.loads(text)
            except Exception:
                return 200, text
            if isinstance(data, dict) and data.get("code", 0) != 0:
                return int(data.get("code", 500)), str(data.get("msg", "error"))
            out_data = data["data"] if (isinstance(data, dict) and data.get("data") is not None) else data
            return 200, json.dumps(out_data) if isinstance(out_data, dict) else str(out_data)

        def _query_http(q_str: str):
            try:
                resp = requests.get(f"{WRAPPER_URL}/key?{q_str}", timeout=60.0)
                if resp.status_code == 200:
                    return _normalize_body(resp.text)
                return resp.status_code, resp.text
            except Exception as e:
                return 502, str(e)

        clean_query = f"adamId={urllib.parse.quote(str(adam_id))}&uri={urllib.parse.quote(skd_uri, safe='')}"
        code, res_text = _query_http(clean_query)
        if (code != 200 or not self._response_has_key_material(res_text)) and skd_uri:
            m_pid = re.search(r"/[pP](\d+)/", skd_uri)
            if m_pid and m_pid.group(1) != str(adam_id) and m_pid.group(1) != "000000000":
                alt_query = f"adamId={m_pid.group(1)}&uri={urllib.parse.quote(skd_uri, safe='')}"
                alt_code, alt_text = _query_http(alt_query)
                if alt_code == 200 and (code != 200 or self._response_has_key_material(alt_text)):
                    code, res_text = alt_code, alt_text

        if code != 200:
            raise RuntimeError(f"Wrapper KEY 协议返回错误 ({code}): {res_text}")

        if self._response_has_key_material(res_text):
            self.template_cache[cache_key] = res_text
        return res_text

    async def get_skd_from_stream(self, stream_url: str, client: httpx.AsyncClient):
        try:
            resp = await client.get(stream_url, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Origin": "https://music.apple.com",
                "Accept": "*/*"
            })
            matches = re.findall(r'URI="(skd://[^"]+)"', resp.text)
            for skd in matches:
                if not self.is_fake_skd(skd):
                    return skd
        except Exception as e:
            print(f"⚠️ [WARN] 提取子流 skd:// 失败: {e}")
        return ""

    async def _parse_master_and_pick(self, master_text: str, master_url: str, prefer_quality: str, client: httpx.AsyncClient, fetch_skd: bool = True):
        lines = [l.strip() for l in master_text.splitlines() if l.strip()]
        skd_uri = ""
        for sm in re.findall(r'#EXT-X-SESSION-KEY:.*?URI="(skd://[^"]+)"', master_text):
            if not self.is_fake_skd(sm):
                skd_uri = sm
                break

        group_codecs = {}
        for line in lines:
            if line.startswith("#EXT-X-STREAM-INF:"):
                gm = re.search(r'AUDIO="([^"]+)"', line)
                cm = re.search(r'CODECS="([^"]+)"', line)
                if gm and cm:
                    for c in cm.group(1).split(","):
                        c_clean = c.strip()
                        if re.match(r'^(mp4a|ac-3|ec-3|ac-4|alac)', c_clean, re.I):
                            group_codecs.setdefault(gm.group(1), c_clean.lower())
                            break

        variants = []
        total_lines = len(lines)
        for idx, line in enumerate(lines):
            if line.startswith("#EXT-X-MEDIA:") and "TYPE=AUDIO" in line and 'URI="' in line:
                um = re.search(r'URI="([^"]+)"', line)
                if not um:
                    continue
                stream_url = urllib.parse.urljoin(master_url, um.group(1))
                gm = re.search(r'GROUP-ID="([^"]+)"', line)
                group_id = gm.group(1) if gm else ""
                chm = re.search(r'CHANNELS="([^"]+)"', line)
                channels = (chm.group(1) if chm else "").lower()
                gid_lower = group_id.lower()
                raw_codec = group_codecs.get(group_id, "")
                if not raw_codec:
                    if "joc" in channels or "atmos" in gid_lower or "ec-3" in gid_lower or "ec3" in gid_lower:
                        raw_codec = "ec-3"
                    elif "ac-3" in gid_lower or "ac3" in gid_lower:
                        raw_codec = "ac-3"
                    else:
                        raw_codec = "mp4a.40.2"
                bm = re.search(r'-(\d+)$', group_id)
                if bm:
                    raw_bw_num = int(bm.group(1))
                    if raw_codec in ("ec-3", "ec3", "ac-4", "ac-3") and raw_bw_num > 1000:
                        bw = (raw_bw_num % 1000) * 1000
                    else:
                        bw = raw_bw_num * 1000
                else:
                    bw = 768000 if raw_codec in ("ec-3", "ec3", "ac-4") else 256000
                ch_count = 6 if raw_codec in ("ec-3", "ec3", "ac-4", "ac-3") else 2
                variants.append({
                    "codecs": raw_codec.lower(),
                    "bandwidth": bw,
                    "avgBandwidth": bw,
                    "sampleRate": 48000,
                    "bitDepth": 16,
                    "channels": ch_count,
                    "streamUrl": stream_url,
                    "priority": bw
                })
                continue

            if line.startswith("#EXT-X-STREAM-INF:") and idx + 1 != total_lines:
                if "RESOLUTION=" in line:
                    continue
                nxt = lines[idx + 1]
                if nxt.startswith("#"):
                    continue
                stream_url = urllib.parse.urljoin(master_url, nxt)
                cm = re.search(r'CODECS="([^"]+)"', line)
                codecs = cm.group(1) if cm else "mp4a.40.2"
                abm = re.search(r'AVERAGE-BANDWIDTH=(\d+)', line)
                bm = re.search(r'(?:^|,)\s*BANDWIDTH=(\d+)', line)
                avg_bw = int(abm.group(1)) if abm else 0
                bw = int(bm.group(1)) if bm else avg_bw
                if not avg_bw:
                    avg_bw = bw
                sr = re.search(r"AUDIO-SAMPLERATE=(\d+)", line)
                bd = re.search(r"AUDIO-BITDEPTH=(\d+)", line)
                sr_val = int(sr.group(1)) if sr else 0
                bd_val = int(bd.group(1)) if bd else 0

                aud_m = re.search(r'AUDIO="([^"]+)"', line)
                if aud_m:
                    a_parts = aud_m.group(1).split("-")
                    if len(a_parts) in (3, 4, 5, 6) and a_parts[-1].isdigit() and a_parts[-2].isdigit():
                        if not sr_val:
                            sr_val = int(a_parts[-2])
                        if not bd_val:
                            bd_val = int(a_parts[-1])

                if not sr_val or not bd_val:
                    combined = line + " " + nxt
                    m_sr = re.search(r'(192000|176400|96000|88200|48000|44100)', combined)
                    if m_sr and not sr_val:
                        sr_val = int(m_sr.group(1))
                    m_bd = re.search(r'(?:[-_/]|AUDIO="[^"]*?)(24|16)(?:[-_/."]|$)', combined)
                    if m_bd and not bd_val:
                        bd_val = int(m_bd.group(1))

                lc = codecs.lower()
                ch_count = 6 if lc in ("ec-3", "ec3", "ac-4", "ac-3") else 2
                priority = (200000000 + (bd_val * 10000000) + (sr_val * 100) + (bw // 1000)) if lc == "alac" else bw
                variants.append({
                    "codecs": lc,
                    "bandwidth": bw,
                    "avgBandwidth": avg_bw,
                    "sampleRate": sr_val,
                    "bitDepth": bd_val,
                    "channels": ch_count,
                    "streamUrl": stream_url,
                    "priority": priority
                })

        if not variants:
            raise RuntimeError("Master M3U8 中未找到可用的音轨")

        variants.sort(key=lambda x: x["priority"], reverse=True)
        atmos_vars = [v for v in variants if v["codecs"] in ("ec-3", "ec3", "ac-4")]
        alac_vars = [v for v in variants if v["codecs"] == "alac"]
        hires_vars = [v for v in alac_vars if v["sampleRate"] > 48000 or v["bitDepth"] > 16]
        lossless_vars = [v for v in alac_vars if v["sampleRate"] <= 48000 and v["bitDepth"] <= 16]
        aac_vars = [v for v in variants if v["codecs"] not in ("alac", "ec-3", "ec3", "ac-4")]

        def get_variant_for_quality(q):
            if q == "atmos" and atmos_vars:
                return atmos_vars[0]
            if q == "hi-res-lossless" and hires_vars:
                return hires_vars[0]
            if q == "hi-res-lossless" and alac_vars:
                return alac_vars[0]
            if q == "lossless" and lossless_vars:
                return lossless_vars[0]
            if q == "lossless" and alac_vars:
                return alac_vars[-1]
            if q in ("aac", "lossy-stereo") and aac_vars:
                return aac_vars[0]
            return None

        picked = get_variant_for_quality(prefer_quality)
        if not picked and FALLBACK_QUALITY:
            picked = get_variant_for_quality(FALLBACK_QUALITY)
        if not picked:
            if alac_vars:
                picked = alac_vars[0]
            elif aac_vars:
                picked = aac_vars[0]
            else:
                picked = variants[0]

        if fetch_skd and not skd_uri:
            skd_uri = await self.get_skd_from_stream(picked["streamUrl"], client)

        picked["skdUri"] = skd_uri
        return picked

    def _parse_media_playlist(self, text: str, playlist_url: str, fallback_adam_id: str, fallback_skd: str):
        file_name = urllib.parse.urlparse(playlist_url).path.rsplit("/", 1)[-1]
        m_adam = re.search(r"_A(\d+)_", file_name)
        adam_id = m_adam.group(1) if m_adam else str(fallback_adam_id)

        init_seg = None
        key_uri = None
        key_iv = None
        current_key = None
        current_iv = None
        duration = 0.0
        pending_duration = 0.0
        pending_range = None
        next_offset = 0
        segments = []
        is_multi_file = False

        def _byterange(val: str, default_off: int):
            parts = val.replace('"', '').strip().split("@")
            length = int(parts[0])
            start = int(parts[1]) if len(parts) != 1 else default_off
            return start, start + length - 1

        for raw in text.splitlines():
            line = raw.strip()
            if not line:
                continue
            if line.startswith("#EXT-X-KEY:"):
                line_lower = line.lower()
                if (
                    'uri="data:' in line_lower
                    or "com.microsoft.playready" in line_lower
                    or "edef8ba9-79d6-4ace-a3c8-27dcd51d21ed" in line_lower
                    or "9a04f079-9840-4286-ab92-e65be0885f95" in line_lower
                ):
                    continue
                if "keyformat=" in line_lower and "com.apple.streamingkeydelivery" not in line_lower and "identity" not in line_lower:
                    continue
                m_method = re.search(r"METHOD=([^,]+)", line)
                m_uri = re.search(r'URI="([^"]+)"', line)
                m_iv = re.search(r"IV=0x([0-9a-fA-F]{32})", line, re.I)
                method = m_method.group(1) if m_method else ""
                uri = m_uri.group(1) if m_uri else ""
                current_key = None if (method == "NONE" or not uri) else uri
                current_iv = bytes.fromhex(m_iv.group(1)) if m_iv else None
                if current_key and not self.is_fake_skd(current_key) and not key_uri:
                    key_uri = current_key
                    if current_iv:
                        key_iv = current_iv
            elif line.startswith("#EXT-X-MAP:"):
                m_uri = re.search(r'URI="([^"]+)"', line)
                m_rng = re.search(r'BYTERANGE="([^"]+)"', line)
                if not m_uri:
                    raise RuntimeError("子流 M3U8 缺少有效的 #EXT-X-MAP")
                init_url = urllib.parse.urljoin(playlist_url, m_uri.group(1))
                if m_rng:
                    start, end = _byterange(m_rng.group(1), 0)
                    init_seg = {
                        "url": init_url,
                        "start": start,
                        "end": end,
                        "init": True
                    }
                    next_offset = end + 1
                else:
                    is_multi_file = True
                    init_seg = {
                        "url": init_url,
                        "start": None,
                        "end": None,
                        "init": True
                    }
            elif line.startswith("#EXTINF:"):
                try:
                    pending_duration = float(line[8:].split(",")[0])
                except Exception:
                    pending_duration = 0.0
            elif line.startswith("#EXT-X-BYTERANGE:"):
                start, end = _byterange(line[17:], next_offset)
                next_offset = end + 1
                pending_range = (start, end)
            elif not line.startswith("#"):
                seg_url = urllib.parse.urljoin(playlist_url, line)
                if current_key == FIXED_KEY_URI or self.is_fake_skd(current_key or ""):
                    seg_key = "fixed" if current_key else None
                else:
                    seg_key = "track"
                if pending_range is not None:
                    start, end = pending_range
                    pending_range = None
                else:
                    is_multi_file = True
                    start, end = None, None
                if init_seg and seg_url != init_seg["url"]:
                    is_multi_file = True
                segments.append({
                    "url": seg_url,
                    "start": start,
                    "end": end,
                    "time": duration,
                    "duration": pending_duration,
                    "key": seg_key,
                    "keyUri": current_key if seg_key == "track" else None,
                    "keyIv": current_iv
                })
                duration += pending_duration
                pending_duration = 0.0

        if not key_uri and fallback_skd:
            key_uri = fallback_skd
            for seg in segments:
                if seg["key"] is None:
                    seg["key"] = "track"

        if not init_seg or not segments:
            raise RuntimeError("M3U8 子流未包含有效分片")

        if not m_adam and init_seg.get("url"):
            m_init_adam = re.search(r"/(?:aod|vod)/\d+/\d+/(\d+)/", init_seg["url"])
            if m_init_adam:
                adam_id = m_init_adam.group(1)

        total_size = (segments[-1]["end"] + 1) if segments[-1]["end"] is not None else 0
        return {
            "url": init_seg["url"],
            "adamId": adam_id,
            "songId": str(fallback_adam_id),
            "keyUri": key_uri,
            "keyIv": key_iv,
            "init": init_seg,
            "segments": segments,
            "duration": duration,
            "size": total_size,
            "isMultiFile": is_multi_file
        }

    async def resolve_track(self, song_id: str, prefer_quality: str = "lossless", is_video: bool = False):
        cache_key = f"{'mv_' if is_video else ''}{song_id}_{prefer_quality}"
        if cache_key in self.track_cache:
            return self.track_cache[cache_key]

        headers = dict(self.api.headers)
        mu_token = await asyncio.to_thread(self.api._get_media_user_token, self.api.storefront)
        if mu_token:
            headers["Media-User-Token"] = mu_token

        client = self._get_audio_http_client()
        master_url = ""
        master_text = ""

        if is_video:
            mv_meta = await self.get_mv_metadata(song_id)
            master_url = mv_meta.get("masterUrl", "")
            master_text = mv_meta.get("masterBody", "")

        if not master_url and prefer_quality in ("hi-res-lossless", "lossless", "atmos"):
            master_url = await asyncio.to_thread(self.check_m3u8_from_wrapper, song_id)

        if not master_url:
            api_url = f"https://amp-api.music.apple.com/v1/catalog/{self.api.storefront}/songs/{song_id}?extend=extendedAssetUrls"
            try:
                resp = await client.get(api_url, headers=headers)
                if resp.status_code == 200:
                    data = resp.json().get("data", [])
                    if data:
                        master_url = data[0].get("attributes", {}).get("extendedAssetUrls", {}).get("enhancedHls", "")
            except Exception:
                pass

        if not master_url:
            master_url = await asyncio.to_thread(self.check_m3u8_from_wrapper, song_id)
        if not master_url:
            raise RuntimeError(f"无法获取曲目 {song_id} 的 HLS 播放列表")

        if not master_text:
            m_resp = await client.get(master_url)
            m_resp.raise_for_status()
            master_text = m_resp.text
        picked = await self._parse_master_and_pick(master_text, master_url, prefer_quality, client)

        sub_resp = await client.get(picked["streamUrl"])
        sub_resp.raise_for_status()
        playlist = self._parse_media_playlist(sub_resp.text, picked["streamUrl"], song_id, picked["skdUri"])
        playlist["codecs"] = picked["codecs"]
        playlist["sampleRate"] = picked["sampleRate"]
        playlist["bitDepth"] = picked["bitDepth"]
        playlist["bandwidth"] = picked.get("bandwidth", 0)
        playlist["avgBandwidth"] = picked.get("avgBandwidth", 0)
        playlist["channels"] = picked.get("channels", 6 if picked["codecs"] in ("ec-3", "ec3", "ac-4", "ac-3") else 2)
        playlist["streamUrl"] = picked["streamUrl"]

        if not is_video:
            self._store_audio_metrics(song_id, prefer_quality, playlist)
        self.track_cache[cache_key] = playlist
        return playlist

    async def _fetch_range_bytes(self, client: httpx.AsyncClient, url: str, start: Optional[int], end: Optional[int]):
        has_range = start is not None and end is not None
        length = (end - start + 1) if has_range else 0
        for attempt in range(4):
            if client.is_closed:
                raise asyncio.CancelledError()
            try:
                headers = {"User-Agent": "Mozilla/5.0"}
                if has_range:
                    headers["Range"] = f"bytes={start}-{end}"
                resp = await client.get(url, headers=headers)
                resp.raise_for_status()
                buf = resp.content
                if has_range and resp.status_code == 200 and max(len(buf), length) != length:
                    buf = buf[start : end + 1]
                return buf
            except asyncio.CancelledError:
                raise
            except Exception:
                if client.is_closed or attempt == 3:
                    raise
                await asyncio.sleep(0.4 * (2 ** attempt))

    async def get_patched_init(self, track_info: dict, client: httpx.AsyncClient):
        cache_key = f"{track_info['url']}_{track_info['init']['start']}_{track_info['init']['end']}"
        if cache_key in self.init_cache:
            track_info["tenc"] = self.init_tenc_cache.get(cache_key) or {}
            return self.init_cache[cache_key]
        raw_init = await self._fetch_range_bytes(client, track_info["url"], track_info["init"]["start"], track_info["init"]["end"])
        tenc_info = await asyncio.to_thread(_extract_tenc_info, raw_init)
        patched = await asyncio.to_thread(_patch_init_mp4, raw_init)
        self.init_tenc_cache[cache_key] = tenc_info
        self.init_cache[cache_key] = patched
        track_info["tenc"] = tenc_info
        return patched

    async def decrypt_segment(self, track_info: dict, seg: dict, patched_init: bytes, client: httpx.AsyncClient):
        seg_url = seg.get("url") or track_info["url"]
        raw_seg = await self._fetch_range_bytes(client, seg_url, seg["start"], seg["end"])
        seg_key = seg["key"]
        if not seg_key:
            return raw_seg

        target_uri = FIXED_KEY_URI if seg_key == "fixed" else (seg.get("keyUri") or track_info["keyUri"])
        fallback_iv = seg.get("keyIv") or track_info.get("keyIv")
        fallback_song_id = track_info.get("songId") or ""
        aes_pair = await asyncio.to_thread(self.get_aes_key, track_info["adamId"], target_uri, False, fallback_iv, fallback_song_id)
        if aes_pair is None and seg_key == "track":
            aes_pair = await asyncio.to_thread(self.get_aes_key, track_info["adamId"], target_uri, True, fallback_iv, fallback_song_id)
        if aes_pair is None:
            raise RuntimeError(f"无法获取曲目 {track_info['adamId']} 的 AES 解密密钥 (uri={target_uri})")

        key_bytes, iv_bytes = aes_pair
        tenc = track_info.get("tenc") or {}
        return await asyncio.to_thread(
            _decrypt_fmp4_cbcs,
            raw_seg,
            key_bytes,
            iv_bytes,
            int(tenc.get("crypt_blocks") or 0),
            int(tenc.get("skip_blocks") or 0),
            tenc.get("constant_iv")
        )

    def _get_audio_http_client(self) -> httpx.AsyncClient:
        if self._audio_http_client is None or self._audio_http_client.is_closed:
            self._audio_http_client = httpx.AsyncClient(
                timeout=30.0,
                verify=False,
                limits=httpx.Limits(max_keepalive_connections=40, max_connections=80)
            )
        return self._audio_http_client

    @staticmethod
    def fix_fmp4_duration(init_bytes: bytes, total_duration_sec: float) -> bytes:
        if not total_duration_sec or total_duration_sec <= 0:
            return init_bytes
        data = bytearray(init_bytes)
        movie_timescale = 1000
        mvhd_idx = data.find(b'mvhd')
        if mvhd_idx != -1:
            mv_v = data[mvhd_idx + 4]
            ts_off = mvhd_idx + 16 if mv_v == 0 else mvhd_idx + 24
            movie_timescale = int.from_bytes(data[ts_off:ts_off+4], 'big')

        def patch_box(box_name: bytes, is_tkhd=False):
            idx = data.find(box_name)
            if idx == -1:
                return
            version = data[idx + 4]
            if is_tkhd:
                dur_offset = (idx + 24) if version == 0 else (idx + 32)
                new_dur = int(total_duration_sec * movie_timescale)
                if version == 0:
                    data[dur_offset:dur_offset+4] = new_dur.to_bytes(4, 'big')
                else:
                    data[dur_offset:dur_offset+8] = new_dur.to_bytes(8, 'big')
                return
            ts_off = (idx + 16) if version == 0 else (idx + 24)
            dur_off = (idx + 20) if version == 0 else (idx + 28)
            ts = int.from_bytes(data[ts_off:ts_off+4], 'big')
            new_dur = int(total_duration_sec * ts)
            if version == 0:
                data[dur_off:dur_off+4] = new_dur.to_bytes(4, 'big')
            else:
                data[dur_off:dur_off+8] = new_dur.to_bytes(8, 'big')

        try:
            patch_box(b'mvhd')
            patch_box(b'tkhd', is_tkhd=True)
            patch_box(b'mdhd')
        except Exception:
            pass
        return bytes(data)

    @staticmethod
    def build_audio_layout(track_info: dict):
        cached = track_info.get("_layout")
        if cached is not None:
            return cached
        init_info = track_info.get("init") or {}
        if init_info.get("start") is None or init_info.get("end") is None:
            return None
        init_len = int(init_info["end"]) - int(init_info["start"]) + 1
        if init_len <= 0:
            return None
        entries = [{"kind": "init", "seg_idx": -1, "start": 0, "end": init_len - 1, "length": init_len}]
        cursor = init_len
        for idx, seg in enumerate(track_info.get("segments") or []):
            if seg.get("start") is None or seg.get("end") is None:
                return None
            seg_len = int(seg["end"]) - int(seg["start"]) + 1
            if seg_len <= 0:
                return None
            entries.append({"kind": "seg", "seg_idx": idx, "start": cursor, "end": cursor + seg_len - 1, "length": seg_len})
            cursor += seg_len
        layout = (entries, cursor)
        track_info["_layout"] = layout
        return layout

    async def ensure_track_keys(self, track_info: dict, fallback_song_id: str = ""):
        seen_uris = set()
        for seg in track_info.get("segments") or []:
            if seg.get("key") == "track":
                t_uri = seg.get("keyUri") or track_info.get("keyUri")
                if t_uri and t_uri not in seen_uris:
                    seen_uris.add(t_uri)
                    t_iv = seg.get("keyIv") or track_info.get("keyIv")
                    fb_sid = track_info.get("songId") or fallback_song_id
                    pair = await asyncio.to_thread(self.get_aes_key, track_info["adamId"], t_uri, False, t_iv, fb_sid)
                    if pair is None:
                        pair = await asyncio.to_thread(self.get_aes_key, track_info["adamId"], t_uri, True, t_iv, fb_sid)
                    if pair is None:
                        raise RuntimeError(f"无法获取曲目 {track_info['adamId']} 的 AES 解密密钥 (uri={t_uri})")

    async def get_audio_init_bytes(self, track_info: dict) -> bytes:
        init_info = track_info["init"]
        cache_key = f"init:{track_info['url']}:{init_info['start']}:{init_info['end']}:{round(float(track_info.get('duration') or 0), 2)}"
        cached = self.audio_seg_cache.get(cache_key)
        if cached is not None:
            return cached
        client = self._get_audio_http_client()
        patched_init = await self.get_patched_init(track_info, client)
        total_dur = float(track_info.get("duration") or 0)
        if total_dur > 0:
            patched_init = self.fix_fmp4_duration(patched_init, total_dur)
        self.audio_seg_cache[cache_key] = patched_init
        return patched_init

    async def get_audio_segment_bytes(self, track_info: dict, seg_idx: int) -> bytes:
        segments = track_info["segments"]
        if seg_idx < 0 or seg_idx >= len(segments):
            raise IndexError("audio segment index out of range")
        seg = segments[seg_idx]
        seg_url = seg.get("url") or track_info["url"]
        cache_key = f"seg:{seg_url}:{seg['start']}:{seg['end']}"
        cached = self.audio_seg_cache.get(cache_key)
        if cached is not None:
            return cached

        existing = self._audio_seg_inflight.get(cache_key)
        if existing is not None and not existing.done():
            return await asyncio.shield(existing)

        async def _run():
            client = self._get_audio_http_client()
            patched_init = await self.get_audio_init_bytes(track_info)
            decrypted = await self.decrypt_segment(track_info, seg, patched_init, client)
            self.audio_seg_cache[cache_key] = decrypted
            return decrypted

        task = asyncio.create_task(_run())
        self._audio_seg_inflight[cache_key] = task

        def _cleanup(t, k=cache_key):
            if self._audio_seg_inflight.get(k) is t:
                self._audio_seg_inflight.pop(k, None)
            if not t.cancelled():
                try:
                    t.exception()
                except Exception:
                    pass

        task.add_done_callback(_cleanup)
        return await asyncio.shield(task)

    def prefetch_audio_segments(self, track_info: dict, start_idx: int, count: int = 6):
        segments = track_info.get("segments") or []
        total = len(segments)
        end_idx = min(total, max(0, start_idx) + count)
        for idx in range(max(0, start_idx), end_idx):
            seg = segments[idx]
            seg_url = seg.get("url") or track_info["url"]
            cache_key = f"seg:{seg_url}:{seg['start']}:{seg['end']}"
            if cache_key in self.audio_seg_cache or cache_key in self._audio_seg_inflight:
                continue

            async def _bg_fetch(i=idx):
                async with self._audio_prefetch_sem:
                    await self.get_audio_segment_bytes(track_info, i)

            task = asyncio.create_task(_bg_fetch())

            def _ignore_exc(t):
                if not t.cancelled():
                    try:
                        t.exception()
                    except Exception:
                        pass

            task.add_done_callback(_ignore_exc)

    def _get_mv_http_client(self) -> httpx.AsyncClient:
        if self._mv_http_client is None or self._mv_http_client.is_closed:
            self._mv_http_client = httpx.AsyncClient(
                timeout=30.0,
                verify=False,
                limits=httpx.Limits(max_keepalive_connections=40, max_connections=80)
            )
        return self._mv_http_client

    async def _parse_mv_master_and_pick(self, master_text: str, master_url: str, client: httpx.AsyncClient, max_bitrate: int = 0, max_height: int = 0, prefer_lowest_bitrate: bool = False):
        lines = [l.strip() for l in (master_text or "").splitlines() if l.strip()]
        skd_uri = ""
        for sm in re.findall(r'#EXT-X-SESSION-KEY:.*?URI="(skd://[^"]+)"', master_text or ""):
            if not self.is_fake_skd(sm):
                skd_uri = sm
                break

        group_audio_codecs = {}
        for line in lines:
            if line.startswith("#EXT-X-STREAM-INF:"):
                gm = re.search(r'AUDIO="([^"]+)"', line)
                cm = re.search(r'CODECS="([^"]+)"', line)
                if gm and cm:
                    for c in cm.group(1).split(","):
                        c_clean = c.strip()
                        if re.match(r"^(mp4a|ec-3|ec3|ac-3|ac-4|alac)", c_clean, re.I):
                            group_audio_codecs.setdefault(gm.group(1), c_clean)
                            break

        audio_groups = {}
        video_variants = []
        total_lines = len(lines)

        for idx, line in enumerate(lines):
            if line.startswith("#EXT-X-MEDIA:") and "TYPE=AUDIO" in line and 'URI="' in line:
                um = re.search(r'URI="([^"]+)"', line)
                gm = re.search(r'GROUP-ID="([^"]+)"', line)
                if not um or not gm:
                    continue
                gid = gm.group(1)
                a_url = urllib.parse.urljoin(master_url, um.group(1))
                chm = re.search(r'CHANNELS="([^"]+)"', line)
                ch_str = (chm.group(1) if chm else "").lower()
                gid_l = gid.lower()
                is_atmos = "joc" in ch_str or "atmos" in gid_l or "ec-3" in gid_l or "ec3" in gid_l
                is_ac3 = "ac-3" in gid_l or "ac3" in gid_l
                bm = re.search(r'-(\d+)$', gid)
                bw = int(bm.group(1)) * 1000 if bm else (768000 if is_atmos else 256000)
                audio_codec = group_audio_codecs.get(gid) or ("ec-3" if is_atmos else ("ac-3" if is_ac3 else "mp4a.40.2"))
                audio_groups.setdefault(gid, []).append({
                    "groupId": gid,
                    "streamUrl": a_url,
                    "isStereoAac": not is_atmos and not is_ac3,
                    "isAtmos": is_atmos,
                    "isDefault": "DEFAULT=YES" in line,
                    "bandwidth": bw,
                    "codec": audio_codec
                })
            elif line.startswith("#EXT-X-STREAM-INF:") and idx + 1 < total_lines:
                rm = re.search(r'RESOLUTION=(\d+)x(\d+)', line)
                if not rm:
                    continue
                nxt = lines[idx + 1]
                if nxt.startswith("#"):
                    continue
                w, h = int(rm.group(1)), int(rm.group(2))
                abm = re.search(r'AVERAGE-BANDWIDTH=(\d+)', line)
                bm = re.search(r'(?:^|,)\s*BANDWIDTH=(\d+)', line)
                avg_bw = int(abm.group(1)) if abm else 0
                peak_bw = int(bm.group(1)) if bm else avg_bw
                eff_bw = avg_bw or peak_bw
                cm = re.search(r'CODECS="([^"]+)"', line)
                codecs = cm.group(1) if cm else ""
                cl = codecs.lower()
                am = re.search(r'AUDIO="([^"]+)"', line)
                audio_group = am.group(1) if am else ""
                line_u = line.upper()
                is_hdr = "dvh1" in cl or "dvhe" in cl or "VIDEO-RANGE=PQ" in line_u or "VIDEO-RANGE=HLG" in line_u
                is_avc = "avc1" in cl
                video_variants.append({
                    "width": w,
                    "height": h,
                    "bandwidth": peak_bw,
                    "avgBandwidth": eff_bw,
                    "codecs": codecs,
                    "audioGroup": audio_group,
                    "streamUrl": urllib.parse.urljoin(master_url, nxt),
                    "isAvc": is_avc,
                    "isHdr": is_hdr
                })

        if not video_variants:
            raise RuntimeError("MV Master M3U8 中未找到可用视频流")

        candidates = video_variants
        if max_height and max_height > 0:
            within_h = [v for v in candidates if v["height"] <= max_height]
            if within_h:
                candidates = within_h
            else:
                candidates = [min(candidates, key=lambda v: (v["height"], v["avgBandwidth"]))]

        if max_bitrate and max_bitrate > 0:
            cap = int(max_bitrate) * 1000
            within = [v for v in candidates if v["avgBandwidth"] <= cap]
            if within:
                candidates = within

        def _has_stereo_aac(v):
            return 1 if any(a["isStereoAac"] for a in audio_groups.get(v["audioGroup"], [])) else 0

        candidates.sort(
            key=lambda v: (
                1 if (v["isAvc"] and not v["isHdr"]) else 0,
                0 if v["isHdr"] else 1,
                v["width"] * v["height"],
                _has_stereo_aac(v),
                -v["avgBandwidth"] if prefer_lowest_bitrate else v["avgBandwidth"],
                -v["bandwidth"] if prefer_lowest_bitrate else v["bandwidth"]
            ),
            reverse=True
        )
        picked_video = candidates[0]

        picked_audio = None
        group_audios = audio_groups.get(picked_video["audioGroup"], [])
        all_audios = [a for arr in audio_groups.values() for a in arr]
        stereo_group = [a for a in group_audios if a["isStereoAac"]]
        stereo_all = [a for a in all_audios if a["isStereoAac"]]
        audio_pool = stereo_group or stereo_all or group_audios or all_audios
        if audio_pool:
            audio_pool = sorted(
                audio_pool,
                key=lambda a: (1 if a["isStereoAac"] else 0, 1 if a["isDefault"] else 0, a["bandwidth"]),
                reverse=True
            )
            picked_audio = audio_pool[0]

        return {"video": picked_video, "audio": picked_audio, "skdUri": skd_uri}

    async def _acquire_mv_drm_key(self, adam_id: str, pr_uri: str, wv_uri: str, fp_uri: str, client: httpx.AsyncClient, mu_token: str) -> bytes:
        import hashlib
        if not pr_uri and not wv_uri and fp_uri and self.is_fake_skd(fp_uri):
            from rinha.constants import PREFETCH_KEY
            return bytes(PREFETCH_KEY)
        cache_id = f"{adam_id}|{pr_uri}|{wv_uri}|{fp_uri}"
        cached = self.mv_key_cache.get(cache_id)
        if cached is not None:
            return cached

        db_key_uri = (
            f"mv:{fp_uri}"
            if (fp_uri and not self.is_fake_skd(fp_uri))
            else f"mv:{adam_id}:{hashlib.sha256(cache_id.encode('utf-8')).hexdigest()[:32]}"
        )
        db_pair = await asyncio.to_thread(self._load_aes_key_from_db, db_key_uri)
        if db_pair is not None and db_pair[0]:
            self.mv_key_cache[cache_id] = db_pair[0]
            return db_pair[0]

        headers = self._build_mv_webplayback_headers(mu_token)
        kid_match = re.search(r"skd://(?:.*/)?([A-Fa-f0-9]{32})", fp_uri or "", re.I)
        kid_hex = kid_match.group(1).lower() if kid_match else ""

        last_err = None
        target_pr = pr_uri
        if not target_pr and kid_hex:
            try:
                target_pr = mv_stream.create_playready_object_uri(kid_hex)
            except Exception:
                target_pr = ""

        if target_pr:
            try:
                wrm_header = mv_stream.parse_playready_pssh(target_pr)
                challenge_xml = mv_stream.playready_cdm.build_challenge(wrm_header)
                challenge_b64 = base64.b64encode(challenge_xml.encode("utf-8")).decode("ascii")
                resp = await client.post(
                    "https://play.itunes.apple.com/WebObjects/MZPlay.woa/wa/acquireWebPlaybackLicense",
                    headers=headers,
                    json={
                        "challenge": challenge_b64,
                        "key-system": "com.microsoft.playready",
                        "uri": target_pr,
                        "adamId": str(adam_id),
                        "isLibrary": False,
                        "user-initiated": True
                    }
                )
                resp.raise_for_status()
                lic_b64 = resp.json().get("license")
                if not lic_b64:
                    raise RuntimeError(f"PlayReady 响应缺少 license: {resp.text[:160]}")
                key_bytes = mv_stream.playready_cdm.parse_license(mv_stream._b64_decode(lic_b64))
                self.mv_key_cache[cache_id] = key_bytes
                await asyncio.to_thread(self._save_aes_key_to_db, str(adam_id), db_key_uri, key_bytes, b"", "playready")
                return key_bytes
            except Exception as e:
                last_err = e

        wv_target = wv_uri or fp_uri
        if wv_target or kid_hex:
            try:
                signed_chal, req_msg, req_uri = mv_stream.widevine_cdm.build_challenge(wv_target, kid_hex)
                challenge_b64 = base64.b64encode(signed_chal).decode("ascii")
                resp = await client.post(
                    "https://play.itunes.apple.com/WebObjects/MZPlay.woa/wa/acquireWebPlaybackLicense",
                    headers=headers,
                    json={
                        "challenge": challenge_b64,
                        "key-system": "com.widevine.alpha",
                        "uri": req_uri,
                        "adamId": str(adam_id),
                        "isLibrary": False,
                        "user-initiated": True
                    }
                )
                resp.raise_for_status()
                lic_b64 = resp.json().get("license")
                if not lic_b64:
                    raise RuntimeError(f"Widevine 响应缺少 license: {resp.text[:160]}")
                key_bytes = mv_stream.widevine_cdm.parse_license(mv_stream._b64_decode(lic_b64), req_msg)
                self.mv_key_cache[cache_id] = key_bytes
                await asyncio.to_thread(self._save_aes_key_to_db, str(adam_id), db_key_uri, key_bytes, b"", "widevine")
                return key_bytes
            except Exception as e:
                last_err = RuntimeError(f"PlayReady: {last_err}; Widevine: {e}")

        raise RuntimeError(f"无法获取 MV {adam_id} 解密密钥: {last_err}")

    async def prepare_mv_session(self, video_id: str, max_bitrate: int = 0, max_height: int = 0, prefer_lowest_bitrate: bool = False) -> dict:
        vid = str(video_id).strip()
        cache_key = f"mv_{vid}_{int(max_bitrate or 0)}_{int(max_height or 0)}_{1 if prefer_lowest_bitrate else 0}"
        cached = self.mv_session_cache.get(cache_key)
        if cached is not None:
            return cached

        existing = self._mv_session_inflight.get(cache_key)
        if existing is not None and not existing.done():
            return await asyncio.shield(existing)

        async def _build_session():
            mv_meta = await self.get_mv_metadata(vid)
            master_url = mv_meta.get("masterUrl", "")
            master_text = mv_meta.get("masterBody", "")
            if not master_url or not master_text:
                raise RuntimeError(f"无法获取 MV {vid} 的 Master 播放列表")

            mu_token = await asyncio.to_thread(self.api._get_media_user_token, self.api.storefront)
            if not mu_token:
                raise RuntimeError("缺少 Media-User-Token，无法获取 MV License")

            media_client = self._get_mv_http_client()
            lic_client = self.api._get_worker_client()
            picked = await self._parse_mv_master_and_pick(
                master_text,
                master_url,
                media_client,
                max_bitrate=max_bitrate,
                max_height=max_height,
                prefer_lowest_bitrate=prefer_lowest_bitrate
            )
            v_meta = picked["video"]
            a_meta = picked["audio"]

            async def _prep_one(stream_url: str, track_base: int, name: str):
                pl_resp = await media_client.get(stream_url, headers={"User-Agent": "Mozilla/5.0"})
                pl_resp.raise_for_status()
                pl = mv_stream.parse_mv_media_playlist(pl_resp.text, stream_url)
                raw_init = await self._fetch_range_bytes(media_client, pl["init"]["url"], pl["init"]["start"], pl["init"]["end"])

                keys_map: Dict[str, bytes] = {}
                seen = set()
                for seg in pl["segments"]:
                    kid_key = f"{seg['prKey']}|{seg['wvKey']}|{seg['fpKey']}"
                    if kid_key == "||" or kid_key in seen:
                        continue
                    seen.add(kid_key)
                    keys_map[kid_key] = await self._acquire_mv_drm_key(
                        vid, seg["prKey"], seg["wvKey"], seg["fpKey"], lic_client, mu_token
                    )

                keep_h = b"vide" if name == "video" else b"soun"
                stream_obj = await asyncio.to_thread(mv_stream.MVStream, raw_init, track_base, keep_h)
                print(
                    f"🔎 [MV INIT] ID={vid} {name} handlers={stream_obj.track_handlers} "
                    f"dropped={stream_obj.dropped_tracks}"
                )
                return {
                    "name": name,
                    "playlist": pl,
                    "rawInit": raw_init,
                    "clearInit": stream_obj.clear_init,
                    "trackBase": track_base,
                    "keys": keys_map,
                    "streamUrl": stream_url,
                    "stream": stream_obj
                }

            if a_meta and a_meta.get("streamUrl"):
                v_prep, a_prep = await asyncio.gather(
                    _prep_one(v_meta["streamUrl"], 1, "video"),
                    _prep_one(a_meta["streamUrl"], 100, "audio")
                )
            else:
                v_prep = await _prep_one(v_meta["streamUrl"], 1, "video")
                a_prep = None

            total_dur = max(
                float(v_prep["playlist"]["duration"] or 0.0),
                float(a_prep["playlist"]["duration"] or 0.0) if a_prep else 0.0
            )
            if a_prep is not None:
                muxed_init = await asyncio.to_thread(mv_stream.mux_init, v_prep["stream"], a_prep["stream"], total_dur)
            else:
                muxed_init = v_prep["clearInit"]

            queue = []
            for idx, seg in enumerate(v_prep["playlist"]["segments"]):
                queue.append({"track": "video", "idx": idx, "seg": seg})
            if a_prep is not None:
                for idx, seg in enumerate(a_prep["playlist"]["segments"]):
                    queue.append({"track": "audio", "idx": idx, "seg": seg})
            queue.sort(key=lambda x: (x["seg"]["time"], 0 if x["track"] == "video" else 1))

            v_only_codecs = [
                c.strip() for c in str(v_meta.get("codecs") or "").split(",")
                if c.strip() and not re.match(r"^(mp4a|ec-3|ec3|ac-3|ac-4|alac)", c.strip(), re.I)
            ]
            final_codecs_list = list(v_only_codecs)
            if a_meta and a_meta.get("codec"):
                final_codecs_list.append(a_meta["codec"])
            final_codecs = ",".join(final_codecs_list) if final_codecs_list else str(v_meta.get("codecs") or "")

            eff_bw = int(v_meta.get("avgBandwidth") or v_meta.get("bandwidth") or 8000000)
            if (not max_bitrate and not max_height and not prefer_lowest_bitrate) or vid not in self.mv_metrics_cache:
                self.mv_metrics_cache[vid] = {
                    "width": v_meta["width"],
                    "height": v_meta["height"],
                    "bandwidth": eff_bw,
                    "bitRate": max(1, int(round(eff_bw / 1000))),
                    "codecs": final_codecs
                }

            session = {
                "cacheKey": cache_key,
                "songId": vid,
                "video": v_prep,
                "audio": a_prep,
                "muxedInit": muxed_init,
                "queue": queue,
                "isMux": a_prep is not None,
                "width": v_meta["width"],
                "height": v_meta["height"],
                "codecs": final_codecs,
                "bandwidth": eff_bw,
                "duration": total_dur
            }
            print(
                f"🎬 [MV HLS] ID={vid} {v_meta['width']}x{v_meta['height']} ({final_codecs}) "
                f"dur={total_dur:.1f}s v_segs={len(v_prep['playlist']['segments'])} "
                f"a_segs={len(a_prep['playlist']['segments']) if a_prep else 0} "
                f"keys={len(v_prep['keys'])}/{len(a_prep['keys']) if a_prep else 0}"
            )
            self.mv_session_cache[cache_key] = session
            return session

        task = asyncio.create_task(_build_session())
        self._mv_session_inflight[cache_key] = task

        def _cleanup(t, k=cache_key):
            if self._mv_session_inflight.get(k) is t:
                self._mv_session_inflight.pop(k, None)
            if not t.cancelled():
                try:
                    t.exception()
                except Exception:
                    pass

        task.add_done_callback(_cleanup)
        return await asyncio.shield(task)

    async def decrypt_mv_hls_segment(self, session: dict, track_kind: str, seg_idx: int) -> bytes:
        prep = session["video"] if track_kind == "video" else session.get("audio")
        if not prep:
            raise RuntimeError(f"MV 轨道不存在: {track_kind}")
        segments = prep["playlist"]["segments"]
        if seg_idx < 0 or seg_idx >= len(segments):
            raise IndexError("segment index out of range")

        seg_cache_key = f"{session.get('cacheKey', session['songId'])}:{track_kind}:{seg_idx}"
        cached = self.mv_seg_cache.get(seg_cache_key)
        if cached is not None:
            return cached

        existing = self._mv_seg_inflight.get(seg_cache_key)
        if existing is not None and not existing.done():
            return await asyncio.shield(existing)

        async def _run_seg():
            seg = segments[seg_idx]
            client = self._get_mv_http_client()
            raw_seg = await self._fetch_range_bytes(client, seg["url"], seg["start"], seg["end"])
            kid_key = f"{seg['prKey']}|{seg['wvKey']}|{seg['fpKey']}"
            aes_key = prep["keys"].get(kid_key)
            dbg = f"ID={session['songId']} {track_kind}[{seg_idx}]" if seg_idx <= 2 else ""
            clear_frag, _ = await asyncio.to_thread(
                prep["stream"].fragment,
                raw_seg,
                aes_key,
                False,
                seg_idx + 1,
                False,
                dbg
            )
            self.mv_seg_cache[seg_cache_key] = clear_frag
            return clear_frag

        task = asyncio.create_task(_run_seg())
        self._mv_seg_inflight[seg_cache_key] = task

        def _cleanup_seg(t, k=seg_cache_key):
            if self._mv_seg_inflight.get(k) is t:
                self._mv_seg_inflight.pop(k, None)
            if not t.cancelled():
                try:
                    t.exception()
                except Exception:
                    pass

        task.add_done_callback(_cleanup_seg)
        return await asyncio.shield(task)

    def prefetch_mv_hls_segments(self, session: dict, track_kind: str, start_idx: int, count: int = 10):
        prep = session["video"] if track_kind == "video" else session.get("audio")
        if not prep:
            return
        total = len(prep["playlist"]["segments"])
        end_idx = min(total, max(0, start_idx) + count)
        for idx in range(max(0, start_idx), end_idx):
            seg_cache_key = f"{session.get('cacheKey', session['songId'])}:{track_kind}:{idx}"
            if seg_cache_key in self.mv_seg_cache or seg_cache_key in self._mv_seg_inflight:
                continue

            async def _bg_fetch(i=idx):
                async with self._mv_prefetch_sem:
                    await self.decrypt_mv_hls_segment(session, track_kind, i)

            task = asyncio.create_task(_bg_fetch())

            def _ignore_exc(t):
                if not t.cancelled():
                    try:
                        t.exception()
                    except Exception:
                        pass

            task.add_done_callback(_ignore_exc)

    async def get_stream_metadata(self, song_id: str, prefer_quality: str = "lossless", force_refresh: bool = False, is_video: bool = False):
        cache_key = f"{'mv_' if is_video else ''}{song_id}_{prefer_quality}"
        if force_refresh:
            self.track_cache.pop(cache_key, None)

        track_info = await self.resolve_track(song_id, prefer_quality=prefer_quality, is_video=is_video)
        if track_info.get("isMultiFile"):
            raise RuntimeError("多文件分片流不支持字节区间元数据，回退至服务端直出")
        need_track_key = any(seg.get("key") == "track" for seg in track_info.get("segments", []))
        template_json = None
        aes_key_hex = ""
        aes_iv_hex = ""
        if need_track_key and track_info.get("keyUri"):
            if force_refresh:
                self.template_cache.pop(f"{track_info['adamId']}_{track_info['keyUri']}", None)
                self.aes_key_cache.pop(track_info["keyUri"], None)
            aes_pair = await asyncio.to_thread(
                self.get_aes_key,
                track_info["adamId"],
                track_info["keyUri"],
                force_refresh,
                track_info.get("keyIv"),
                track_info.get("songId") or str(song_id)
            )
            if aes_pair is not None:
                aes_key_hex = aes_pair[0].hex()
                aes_iv_hex = aes_pair[1].hex()
                template_json = self.template_cache.get(f"{track_info['adamId']}_{track_info['keyUri']}")
                if not template_json:
                    template_json = json.dumps({
                        "adamId": track_info["adamId"],
                        "keyUri": track_info["keyUri"],
                        "key": aes_key_hex,
                        "iv": aes_iv_hex,
                        "format": "aes128cbc"
                    })
            else:
                template_json = await asyncio.to_thread(
                    self.fetch_key_from_wrapper,
                    track_info["adamId"],
                    track_info["keyUri"],
                    force_refresh
                )

        metrics = self.estimate_audio_metrics(
            song_id,
            {"durationInMillis": int(round(float(track_info.get("duration") or 0.0) * 1000))},
            prefer_quality=prefer_quality
        )
        return {
            "songId": str(song_id),
            "adamId": track_info["adamId"],
            "url": track_info["url"],
            "codecs": track_info.get("codecs", ""),
            "sampleRate": track_info.get("sampleRate", 0),
            "bitDepth": track_info.get("bitDepth", 0),
            "channels": track_info.get("channels", metrics["channels"]),
            "bitRate": metrics["bitRate"],
            "duration": track_info.get("duration", 0.0),
            "size": track_info.get("size") or metrics["size"],
            "keyUri": track_info.get("keyUri") or "",
            "template": template_json,
            "aesKey": aes_key_hex,
            "aesIv": aes_iv_hex,
            "init": {
                "url": track_info["init"]["url"],
                "start": track_info["init"]["start"],
                "end": track_info["init"]["end"]
            },
            "segments": track_info["segments"]
        }

    def _build_mv_webplayback_headers(self, mu_token: str) -> dict:
        headers = dict(self.api.headers)
        headers["Referer"] = "https://music.apple.com/"
        headers["Content-Type"] = "application/json"
        if mu_token:
            headers["Media-User-Token"] = mu_token
            headers["Music-User-Token"] = mu_token
            headers["x-apple-music-user-token"] = mu_token
        return headers

    async def get_mv_metadata(self, video_id: str, force_refresh: bool = False):
        vid = str(video_id).strip()
        if not force_refresh and vid in self.mv_meta_cache:
            return self.mv_meta_cache[vid]

        mu_token = await asyncio.to_thread(self.api._get_media_user_token, self.api.storefront)
        headers = self._build_mv_webplayback_headers(mu_token)
        master_url = ""

        client = self.api._get_worker_client()
        if mu_token:
            endpoints = [
                "https://play.music.apple.com/WebObjects/MZPlay.woa/wa/webPlayback",
                "https://play.itunes.apple.com/WebObjects/MZPlay.woa/wa/webPlayback"
            ]
            cc = str(self.api.storefront or "").upper()
            payloads = [{"salableAdamId": vid, "countryCode": cc}, {"salableAdamId": vid}] if cc else [{"salableAdamId": vid}]
            for ep in endpoints:
                for pl in payloads:
                    try:
                        resp = await client.post(ep, headers=headers, json=pl)
                        if resp.status_code != 200:
                            continue
                        data = resp.json()
                        song_list = data.get("songList") or []
                        if song_list and isinstance(song_list[0], dict):
                            item = song_list[0]
                            master_url = str(item.get("hls-playlist-url") or "").strip()
                            if not master_url:
                                for asset in (item.get("assets") or []):
                                    flavor = str(asset.get("flavor") or "").lower()
                                    cand_url = str(asset.get("URL") or "").strip()
                                    if cand_url and ".m3u8" in cand_url and "preview" not in flavor and "preview" not in cand_url.lower():
                                        master_url = cand_url
                                        break
                        if master_url:
                            break
                    except Exception as e:
                        print(f"⚠️ [MV Meta] webPlayback 请求失败 (ID={vid}): {e}")
                if master_url:
                    break

        if not master_url:
            master_url = await asyncio.to_thread(self.check_m3u8_from_wrapper, vid)

        if not master_url:
            raise RuntimeError(f"无法获取 MV {vid} 的 HLS Master 播放列表")

        m_resp = await client.get(master_url, headers={"User-Agent": "Mozilla/5.0"})
        m_resp.raise_for_status()
        highest = self._parse_mv_highest_quality(m_resp.text)
        if highest:
            self.mv_metrics_cache[vid] = highest
        result = {
            "songId": vid,
            "masterUrl": master_url,
            "masterBody": m_resp.text,
            "highestQuality": highest
        }
        self.mv_meta_cache[vid] = result
        return result

    def _parse_mv_highest_quality(self, master_text: str) -> dict:
        best = None
        best_key = (-1, -1, -1)
        for raw_line in (master_text or "").splitlines():
            line = raw_line.strip()
            if not line.startswith("#EXT-X-STREAM-INF:"):
                continue
            rm = re.search(r'RESOLUTION=(\d+)x(\d+)', line)
            if not rm:
                continue
            width = int(rm.group(1))
            height = int(rm.group(2))
            abm = re.search(r'AVERAGE-BANDWIDTH=(\d+)', line)
            bm = re.search(r'(?:^|,)\s*BANDWIDTH=(\d+)', line)
            avg_bw = int(abm.group(1)) if abm else 0
            peak_bw = int(bm.group(1)) if bm else 0
            eff_bw = avg_bw or peak_bw
            if eff_bw <= 0:
                continue
            cm = re.search(r'CODECS="([^"]+)"', line)
            codecs = cm.group(1) if cm else ""
            key = (width * height, eff_bw, peak_bw)
            if key > best_key:
                best_key = key
                best = {
                    "width": width,
                    "height": height,
                    "bandwidth": eff_bw,
                    "avgBandwidth": avg_bw,
                    "peakBandwidth": peak_bw,
                    "bitRate": max(1, int(round(eff_bw / 1000))),
                    "codecs": codecs
                }
        return best or {}

    def _store_audio_metrics(self, song_id: str, prefer_quality: str, info: dict):
        sid = str(song_id or "").strip()
        if not sid or not isinstance(info, dict):
            return
        q = str(prefer_quality or STREAM_QUALITY).strip().lower()
        codecs = str(info.get("codecs") or "").lower()
        sr = int(info.get("sampleRate") or 0)
        bd = int(info.get("bitDepth") or 0)
        ch = int(info.get("channels") or (6 if codecs in ("ec-3", "ec3", "ac-4", "ac-3") else 2))
        dur = float(info.get("duration") or 0.0)
        size = int(info.get("size") or 0)
        avg_bw = int(info.get("avgBandwidth") or 0)
        peak_bw = int(info.get("bandwidth") or 0)
        eff_bw = avg_bw or peak_bw
        if size > 0 and dur > 0:
            bit_rate = max(1, int(round(size * 8 / dur / 1000)))
        elif eff_bw > 0:
            bit_rate = max(1, int(round(eff_bw / 1000)))
            if size <= 0 and dur > 0:
                size = int(round(dur * eff_bw / 8))
        elif codecs == "alac" and sr > 0 and bd > 0:
            est_bps = sr * bd * ch * 0.68
            bit_rate = max(1, int(round(est_bps / 1000)))
            if size <= 0 and dur > 0:
                size = int(round(dur * est_bps / 8))
        else:
            bit_rate = 0
        entry = {
            "codecs": codecs,
            "sampleRate": sr,
            "bitDepth": bd,
            "channels": ch,
            "duration": dur,
            "size": size,
            "bandwidth": peak_bw,
            "avgBandwidth": avg_bw,
            "bitRate": bit_rate
        }
        self.audio_metrics_cache[f"{sid}_{q}"] = entry
        self.audio_metrics_cache[sid] = entry

    def record_audio_file_size(self, song_id: str, prefer_quality: str, file_size: int, track_info: dict):
        if not file_size or file_size <= 0:
            return
        merged = dict(track_info or {})
        merged["size"] = int(file_size)
        self._store_audio_metrics(song_id, prefer_quality, merged)

    def estimate_audio_metrics(self, song_id: str, attr: dict = None, force_atmos: bool = False, prefer_quality: str = None) -> dict:
        attr = attr or {}
        sid = str(song_id or "").strip()
        q = str(prefer_quality or STREAM_QUALITY).strip().lower()
        dur_ms = int(attr.get("durationInMillis") or 0)
        dur_sec = (dur_ms / 1000.0) if dur_ms > 0 else 0.0

        cached = self.audio_metrics_cache.get(f"{sid}_{q}") or self.audio_metrics_cache.get(sid)
        if not cached and sid:
            tr = self.track_cache.get(f"{sid}_{q}")
            if tr:
                self._store_audio_metrics(sid, q, tr)
                cached = self.audio_metrics_cache.get(f"{sid}_{q}")

        if cached:
            c_dur = float(cached.get("duration") or 0.0) or dur_sec
            c_size = int(cached.get("size") or 0)
            c_bw = int(cached.get("avgBandwidth") or cached.get("bandwidth") or 0)
            c_br = int(cached.get("bitRate") or 0)
            c_sr = int(cached.get("sampleRate") or 0)
            c_bd = int(cached.get("bitDepth") or 0)
            c_ch = int(cached.get("channels") or 2)
            c_codec = str(cached.get("codecs") or "").lower()
            if c_size <= 0 and c_dur > 0:
                if c_bw > 0:
                    c_size = int(round(c_dur * c_bw / 8))
                elif c_br > 0:
                    c_size = int(round(c_dur * c_br * 1000 / 8))
                elif c_codec == "alac" and c_sr > 0 and c_bd > 0:
                    c_size = int(round(c_dur * c_sr * c_bd * c_ch * 0.68 / 8))
            if c_br <= 0:
                if c_size > 0 and c_dur > 0:
                    c_br = max(1, int(round(c_size * 8 / c_dur / 1000)))
                elif c_bw > 0:
                    c_br = max(1, int(round(c_bw / 1000)))
                elif c_codec == "alac" and c_sr > 0 and c_bd > 0:
                    c_br = max(1, int(round(c_sr * c_bd * c_ch * 0.68 / 1000)))
            if c_br > 0:
                return {
                    "size": max(0, c_size),
                    "bitRate": c_br,
                    "sampleRate": c_sr or (48000 if c_codec in ("ec-3", "ec3", "ac-4", "ac-3") else 44100),
                    "bitDepth": c_bd or 16,
                    "channels": c_ch
                }

        traits = [str(t).lower() for t in (attr.get("audioTraits") or [])]
        has_atmos = bool(force_atmos) or any("atmos" in t or "spatial" in t for t in traits)
        has_hires = "hi-res-lossless" in traits
        has_lossless = "lossless" in traits or has_hires

        def pick_tier(target_q: str) -> str:
            tq = str(target_q or "").strip().lower()
            if tq == "atmos" and has_atmos:
                return "atmos"
            if tq == "hi-res-lossless" and has_hires:
                return "hi-res-lossless"
            if tq == "hi-res-lossless" and has_lossless:
                return "lossless"
            if tq == "lossless" and has_lossless:
                return "lossless"
            if tq in ("aac", "lossy-stereo"):
                return "aac"
            return ""

        tier = pick_tier(q) or pick_tier(FALLBACK_QUALITY)
        if not tier:
            tier = "lossless" if has_lossless else "aac"

        if tier == "atmos":
            sr, bd, ch = 48000, 16, 6
            est_bps = 768000
        elif tier == "hi-res-lossless":
            sr, bd, ch = 96000, 24, 2
            est_bps = int(round(sr * bd * ch * 0.68))
        elif tier == "lossless":
            sr, bd, ch = 44100, 16, 2
            est_bps = int(round(sr * bd * ch * 0.68))
        else:
            sr, bd, ch = 44100, 16, 2
            est_bps = 256000

        bit_rate = max(1, int(round(est_bps / 1000)))
        size = int(round(dur_sec * est_bps / 8)) if dur_sec > 0 else 0
        return {
            "size": size,
            "bitRate": bit_rate,
            "sampleRate": sr,
            "bitDepth": bd,
            "channels": ch
        }

    async def ensure_audio_metrics(self, song_id: str, song_data: dict = None, prefer_quality: str = None):
        sid = str(song_id or "").strip()
        q = str(prefer_quality or STREAM_QUALITY).strip().lower()
        if not sid:
            return None
        cached = self.audio_metrics_cache.get(f"{sid}_{q}")
        if cached:
            return cached
        master_url = (song_data or {}).get("attributes", {}).get("extendedAssetUrls", {}).get("enhancedHls", "")
        if not master_url:
            return None
        try:
            client = self._get_audio_http_client()
            m_resp = await client.get(master_url, timeout=5.0)
            if m_resp.status_code != 200:
                return None
            picked = await self._parse_master_and_pick(m_resp.text, master_url, q, client, fetch_skd=False)
            info = {
                "codecs": picked.get("codecs", ""),
                "sampleRate": picked.get("sampleRate", 0),
                "bitDepth": picked.get("bitDepth", 0),
                "bandwidth": picked.get("bandwidth", 0),
                "avgBandwidth": picked.get("avgBandwidth", 0),
                "channels": picked.get("channels", 2),
                "duration": (int((song_data or {}).get("attributes", {}).get("durationInMillis") or 0) / 1000.0),
                "size": 0
            }
            try:
                sub_resp = await client.get(picked["streamUrl"], timeout=5.0)
                if sub_resp.status_code == 200:
                    pl = self._parse_media_playlist(sub_resp.text, picked["streamUrl"], sid, "")
                    if pl.get("size"):
                        info["size"] = pl["size"]
                    if pl.get("duration"):
                        info["duration"] = pl["duration"]
            except Exception:
                pass
            self._store_audio_metrics(sid, q, info)
            return self.audio_metrics_cache.get(f"{sid}_{q}")
        except Exception:
            return None

    def estimate_video_metrics(self, video_id: str, attr: dict = None) -> dict:
        attr = attr or {}
        vid = str(video_id or "").strip()
        dur_ms = int(attr.get("durationInMillis") or 0)
        dur_sec = (dur_ms / 1000.0) if dur_ms > 0 else 0.0

        cached = self.mv_metrics_cache.get(vid)
        if cached and cached.get("bandwidth", 0) > 0:
            eff_bw = int(cached["bandwidth"])
            bit_rate = max(1, int(round(eff_bw / 1000)))
            size = int(round(dur_sec * eff_bw / 8)) if dur_sec > 0 else 0
            return {
                "size": size,
                "bitRate": bit_rate,
                "width": int(cached.get("width") or 0),
                "height": int(cached.get("height") or 0)
            }

        has_4k = bool(attr.get("has4K"))
        has_hdr = bool(attr.get("hasHDR"))
        if has_4k and has_hdr:
            width, height, est_bps = 3840, 2160, 20000000
        elif has_4k:
            width, height, est_bps = 3840, 2160, 15000000
        elif has_hdr:
            width, height, est_bps = 1920, 1080, 10000000
        else:
            width, height, est_bps = 1920, 1080, 8000000

        bit_rate = max(1, int(round(est_bps / 1000)))
        size = int(round(dur_sec * est_bps / 8)) if dur_sec > 0 else 0
        return {
            "size": size,
            "bitRate": bit_rate,
            "width": width,
            "height": height
        }

    async def ensure_video_metrics(self, video_id: str):
        vid = str(video_id or "").strip()
        if not vid:
            return None
        cached = self.mv_metrics_cache.get(vid)
        if cached:
            return cached
        try:
            await asyncio.wait_for(self.get_mv_metadata(vid), timeout=6.0)
            return self.mv_metrics_cache.get(vid)
        except Exception:
            return None

    async def acquire_mv_license(self, adam_id: str, uri: str, challenge: str):
        mu_token = await asyncio.to_thread(self.api._get_media_user_token, self.api.storefront)
        if not mu_token:
            raise RuntimeError("缺少 Media-User-Token，无法获取 MV PlayReady License")

        headers = self._build_mv_webplayback_headers(mu_token)
        payload = {
            "adamId": str(adam_id),
            "challenge": challenge,
            "isLibrary": False,
            "key-system": "com.microsoft.playready",
            "uri": uri,
            "user-initiated": True
        }

        client = self.api._get_worker_client()
        resp = await client.post(
            "https://play.itunes.apple.com/WebObjects/MZPlay.woa/wa/acquireWebPlaybackLicense",
            headers=headers,
            json=payload
        )
        resp.raise_for_status()
        data = resp.json()
        lic = data.get("license")
        if not lic:
            raise RuntimeError(f"Apple 未返回有效 MV License: status={data.get('status')}")
        return {"license": lic}


apple_api = AppleMusicAPI()
stream_engine = AppleStreamEngine(apple_api)

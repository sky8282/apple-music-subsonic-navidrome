import os
import re
import yaml
import time
import json
import httpx
import base64
import asyncio
import uvicorn
import hashlib
import requests
import shutil
import subprocess
import contextvars
import urllib.parse
import xml.etree.ElementTree as ET
import xml.sax.saxutils as saxutils

from database import db
from pydantic import BaseModel
from cachetools import LRUCache
from fastapi.responses import FileResponse
from typing import Optional, Dict, Any, List, Tuple
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi import FastAPI, Request, Response, Query, BackgroundTasks
from fastapi.responses import JSONResponse, Response, RedirectResponse, StreamingResponse

def is_video_id(id_str: str) -> bool:
    return str(id_str or "").startswith(("vido_", "video_", "mv_", "nmv_"))

def is_amcfy_client(request: Request) -> bool:
    if not request:
        return False
    client_c = str(request.query_params.get("c", "")).lower()
    ua = str(request.headers.get("user-agent", "")).lower()
    return "amcfy" in client_c or "arrow" in client_c or "amcfy" in ua or "arrow" in ua

class SelectiveGZipMiddleware(GZipMiddleware):
    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            path = scope.get("path", "")
            if (
                path.startswith("/rest/stream")
                or path.startswith("/rest/download")
                or path.startswith("/rest/hls")
                or path.startswith("/rest/getCoverArt")
                or path.endswith("/file")
            ):
                await self.app(scope, receive, send)
                return
        await super().__call__(scope, receive, send)

app = FastAPI(title="Apple Music Navidrome & Subsonic Bridge")
app.add_middleware(SelectiveGZipMiddleware, minimum_size=1024)

from apple_music_api import apple_api, stream_engine, ensure_config_file

def load_app_config():
    return ensure_config_file()

APP_CONF = load_app_config()
STOREFRONT = str((APP_CONF.get("stream") or {}).get("storefront") or APP_CONF.get("storefront") or "cn").strip().lower()
SCROBBLE_CONF = APP_CONF.get("scrobble") or {}
STREAM_QUALITY = str((APP_CONF.get("stream") or {}).get("quality") or "atmos").strip().lower()

http_client = httpx.AsyncClient(
    timeout=30.0, 
    limits=httpx.Limits(max_keepalive_connections=50, max_connections=100)
)

NAVIDROME_COVER_MAP = LRUCache(maxsize=10000)

_LOCAL_ALBUMS = None

def get_local_albums():
    global _LOCAL_ALBUMS
    if _LOCAL_ALBUMS is None:
        import json
        base_dir = os.path.dirname(os.path.abspath(__file__))
        json_path = os.path.join(base_dir, "plus", "applemusic_所有女高音.json")
        if os.path.exists(json_path):
            with open(json_path, "r", encoding="utf-8") as f: 
                _LOCAL_ALBUMS = json.load(f)
            for item in _LOCAL_ALBUMS:
                url_str = item.get("url", "")
                al_id = ""
                if url_str:
                    match = re.search(r'/(\d+)(?:\?|$)', url_str)
                    if match: al_id = match.group(1)
                if not al_id: al_id = str(item.get("id", ""))
                if not al_id: continue
                
                pic_url = item.get("cover", item.get("pic_url", ""))
                if pic_url:
                    pic_url = pic_url.replace("http://", "https://")
                    NAVIDROME_COVER_MAP[al_id] = pic_url
                    NAVIDROME_COVER_MAP[f"virtual_mv_album_{al_id}"] = pic_url
                    NAVIDROME_COVER_MAP[f"artist_{al_id}"] = pic_url
        else:
            _LOCAL_ALBUMS = []
    return _LOCAL_ALBUMS

import mv_stream

VIRTUAL_ARTISTS = [
    {"id": "virtual_artist_atmos", "name": "Atmos", "type": "atmos"},
    {"id": "virtual_artist_mv", "name": "MV视频", "type": "mv"}
]

def get_virtual_artist_meta(artist_id: str):
    if not artist_id:
        return None
    clean_id = artist_id[3:] if artist_id.startswith("ar-") else artist_id
    for item in VIRTUAL_ARTISTS:
        if item["id"] == clean_id:
            return item
    return None

def is_virtual_artist_name(name: str) -> bool:
    target = str(name or "").strip().lower()
    if not target:
        return False
    return any(item["name"].lower() == target for item in VIRTUAL_ARTISTS)

def get_virtual_artist_cover_cached(artist_id: str) -> str:
    meta = get_virtual_artist_meta(artist_id)
    if not meta:
        return ""
    vid = meta["id"]
    if vid in NAVIDROME_COVER_MAP:
        return NAVIDROME_COVER_MAP[vid]
    if isinstance(apple_api._file_cache_mem, dict):
        cache_name = (
            f"atmos_albums_v1_{apple_api.storefront}" if meta["type"] == "atmos"
            else (apple_api.mv_rooms_cache_key if meta["type"] == "mv" else "")
        )
        if cache_name:
            cached = apple_api._file_cache_mem.get(cache_name, {}).get("data") or []
            for item in cached:
                raw_url = item.get("attributes", {}).get("artwork", {}).get("url", "")
                pic_url = apple_api.format_artwork(raw_url)
                if pic_url:
                    NAVIDROME_COVER_MAP[vid] = pic_url
                    NAVIDROME_COVER_MAP[f"ar-{vid}"] = pic_url
                    return pic_url
    return ""

async def get_virtual_artist_cover(artist_id: str) -> str:
    meta = get_virtual_artist_meta(artist_id)
    if not meta:
        return ""
    vid = meta["id"]
    cached_pic = get_virtual_artist_cover_cached(vid)
    if cached_pic:
        return cached_pic
    items = []
    if meta["type"] == "atmos":
        items = await apple_api.get_atmos_albums()
    elif meta["type"] == "mv":
        items = await apple_api.get_mv_room_items()
    for item in items:
        raw_url = item.get("attributes", {}).get("artwork", {}).get("url", "")
        pic_url = apple_api.format_artwork(raw_url)
        if pic_url:
            NAVIDROME_COVER_MAP[vid] = pic_url
            NAVIDROME_COVER_MAP[f"ar-{vid}"] = pic_url
            return pic_url
    return ""

def build_nav_virtual_artists(query: str = None) -> list:
    q = str(query or "").strip().lower()
    res = []
    for item in VIRTUAL_ARTISTS:
        if q and q not in item["name"].lower():
            continue
        vid = item["id"]
        pic_url = get_virtual_artist_cover_cached(vid)
        res.append({
            "id": vid, "name": item["name"],
            "coverArt": vid, "cover_art": vid,
            "artistImageUrl": pic_url,
            "smallImageUrl": pic_url, "mediumImageUrl": pic_url,
            "largeImageUrl": pic_url, "albumCount": 1, "album_count": 1
        })
    return res

def build_subsonic_virtual_artists(query: str = None) -> list:
    q = str(query or "").strip().lower()
    res = []
    for item in VIRTUAL_ARTISTS:
        if q and q not in item["name"].lower():
            continue
        vid = item["id"]
        pic_url = get_virtual_artist_cover_cached(vid)
        res.append({
            "id": vid, "name": item["name"],
            "coverArt": vid, "artistImageUrl": pic_url,
            "albumCount": 1
        })
    return res

def map_apple_song(apple_song: dict, force_artist_name: str = None, force_artist_id: str = None, request: Request = None, album_artists: list = None, album_artist_name: str = None) -> dict:
    import hashlib
    import urllib.parse
    attr = apple_song.get("attributes", {})
    rels = apple_song.get("relationships", {})
    song_id = str(apple_song.get("id", ""))
    
    raw_art_url = attr.get("artwork", {}).get("url", "")
    if not raw_art_url and rels.get("albums", {}).get("data"):
        raw_art_url = rels["albums"]["data"][0].get("attributes", {}).get("artwork", {}).get("url", "")
    pic_url = apple_api.format_artwork(raw_art_url)
    if pic_url: NAVIDROME_COVER_MAP[song_id] = pic_url
    
    artist_name = attr.get("artistName") or force_artist_name or "Unknown Artist"
    artists_data = rels.get("artists", {}).get("data", [])
    parsed_artists = apple_api.parse_artists(artist_name, artists_data, fallback_artist_id=force_artist_id)
    formatted_artist_id = parsed_artists[0]["id"] if parsed_artists else "0"

    if album_artists:
        parsed_album_artists = [dict(a) for a in album_artists]
        final_album_artist = album_artist_name or " & ".join(a["name"] for a in parsed_album_artists)
    else:
        rel_albums = rels.get("albums", {}).get("data", [])
        if rel_albums and isinstance(rel_albums[0], dict):
            rel_al_attr = rel_albums[0].get("attributes") or {}
            rel_al_artists = (rel_albums[0].get("relationships") or {}).get("artists", {}).get("data", [])
            if rel_al_attr.get("artistName") or rel_al_artists:
                final_album_artist = rel_al_attr.get("artistName") or artist_name
                parsed_album_artists = apple_api.parse_artists(
                    final_album_artist,
                    rel_al_artists,
                    fallback_artist_id=formatted_artist_id,
                    artist_url=rel_al_attr.get("artistUrl", "")
                )
            else:
                final_album_artist = artist_name
                parsed_album_artists = [dict(a) for a in parsed_artists]
        else:
            final_album_artist = artist_name
            parsed_album_artists = [dict(a) for a in parsed_artists]
    formatted_album_artist_id = parsed_album_artists[0]["id"] if parsed_album_artists else formatted_artist_id

    duration_sec = int(attr.get("durationInMillis", 0)) // 1000
    album_traits = []
    if rels.get("albums", {}).get("data"):
        album_traits = rels["albums"]["data"][0].get("attributes", {}).get("audioTraits", [])
    song_is_atmos = any(
        "atmos" in str(t).lower() or "spatial" in str(t).lower()
        for t in (list(attr.get("audioTraits") or []) + list(album_traits or []))
    )
    audio_metrics = stream_engine.estimate_audio_metrics(song_id, attr, force_atmos=song_is_atmos)
    
    album_id = "1"
    if rels.get("albums", {}).get("data"):
        album_id = str(rels["albums"]["data"][0].get("id", "1"))
        
    if album_id == "1" and attr.get("url"):
        import re
        m = re.search(r'/(?:album|music-video)/(?:[^/]+/)?(\d+)', attr.get("url"))
        if m: album_id = m.group(1)

    raw_title = attr.get("name") or "Unknown Title"
    work_name = attr.get("workName")
    if not work_name and ":" in raw_title:
        work_name = raw_title.split(":")[0].strip()
        
    title = raw_title 
    
    genre_names = attr.get("genreNames")
    if not genre_names:
        genre_names = ["Apple Music"]

    res = {
        "id": song_id, "parent": album_id, "isDir": False,
        "title": title, 
        "album": attr.get("albumName") or "Unknown Album",
        "albumId": album_id, 
        "artist": artist_name, "artistId": formatted_artist_id,
        "albumArtist": final_album_artist, "albumArtistId": formatted_album_artist_id,
        "displayArtist": artist_name, "displayAlbumArtist": final_album_artist,
        "artists": [dict(a) for a in parsed_artists],
        "albumArtists": [dict(a) for a in parsed_album_artists], 
        "track": int(attr.get("trackNumber", 1)), "discNumber": int(attr.get("discNumber", 1)), 
        "coverArt": song_id, "coverUrl": pic_url, "duration": duration_sec,
        "bitRate": audio_metrics["bitRate"],
        "samplingRate": audio_metrics["sampleRate"],
        "bitDepth": audio_metrics["bitDepth"],
        "channelCount": audio_metrics["channels"],
        "suffix": "m4a", 
        "contentType": "audio/mp4", "type": "music", 
        "size": audio_metrics["size"], 
        "releaseDate": attr.get("releaseDate", "2024-01-01")[:10],
        "genre": genre_names[0]
    }
    
    res["genres"] = [{"id": apple_api.resolve_genre_id(g), "name": g} for g in genre_names]
    res["tags"] = {
        "disctotal": [str(attr.get("discNumber", 1))],
        "genre": genre_names
    }

    if "hi-res-lossless" in attr.get("audioTraits", []):
        res["isHiRes"] = True
        res["hires"] = True

    if attr.get("contentRating") == "explicit":
        res["explicit"] = True
        res["rtng"] = 1
        res["parentalWarning"] = True
        res["explicitStatus"] = "e"
        res["explicitstatus"] = "e"

    composer_name = attr.get("composerName") or attr.get("attribution") or ""
    composers_rel = rels.get("composers", {}).get("data", [])
    if composers_rel and not composer_name:
        composer_name = composers_rel[0].get("attributes", {}).get("name", "")

    if work_name and composer_name:
        res["work"] = f"{work_name} ({composer_name})"
    elif work_name:
        res["work"] = work_name

    if composer_name:
        res["composer"] = composer_name
    if attr.get("movementName"):
        res["movement"] = str(attr.get("movementName"))
    if attr.get("isrc"):
        res["isrc"] = str(attr.get("isrc"))
    if attr.get("upc"):
        res["upc"] = str(attr.get("upc"))

    is_feishin = False
    if request:
        ua = str(request.headers.get("user-agent", "")).lower()
        client_c = str(request.query_params.get("c", "")).lower()
        if "feishin" in ua or "feishin" in client_c:
            is_feishin = True

    if is_feishin:
        composer_id = ""
        if composers_rel:
            c_real_id = str(composers_rel[0].get("id", ""))
            if c_real_id: composer_id = f"artist_{c_real_id}"

        if composer_name and not composer_id:
            composer_id = f"artist_name_{urllib.parse.quote(composer_name)}"
            
        if composer_name: res["composer"] = composer_name
        if composer_id: res["composerId"] = composer_id
        
        work_info = work_name or ""
        if composer_name and work_info:
            work_info = f"{work_info} ({composer_name})"
            if composer_id: work_info += f" [ID:{composer_id}]" 
                
        if work_info:
            res["grouping"] = work_info
            res["work"] = work_info
            
        if attr.get("movementName"): res["movementName"] = str(attr.get("movementName"))
        if attr.get("movementNumber"): res["movementNumber"] = int(attr.get("movementNumber"))

    return res

def map_apple_video(apple_video: dict, album_id: str = "video_album_0", force_artist_name: str = None, force_artist_id: str = None, track_num: int = 1) -> dict:
    attr = apple_video.get("attributes", {})
    rels = apple_video.get("relationships", {})
    mv_id = str(apple_video.get("id", ""))
    vido_id = f"vido_{mv_id}"

    raw_art_url = attr.get("artwork", {}).get("url", "")
    pic_url = apple_api.format_artwork(raw_art_url)
    if pic_url:
        NAVIDROME_COVER_MAP[vido_id] = pic_url
        NAVIDROME_COVER_MAP[mv_id] = pic_url

    artist_name = attr.get("artistName") or force_artist_name or "Unknown Artist"
    album_artist = force_artist_name or artist_name
    artist_id = "0"
    artists_data = rels.get("artists", {}).get("data", [])
    if force_artist_id:
        artist_id = force_artist_id.replace("artist_", "")
    elif artists_data:
        artist_id = str(artists_data[0].get("id", "0"))
    formatted_artist_id = f"artist_{artist_id}" if artist_id != "0" else f"artist_name_{urllib.parse.quote(artist_name)}"

    dur_sec = int(attr.get("durationInMillis", 0)) // 1000
    video_metrics = stream_engine.estimate_video_metrics(mv_id, attr)
    release_date = str(attr.get("releaseDate") or "2024-01-01")[:10]
    year_val = 2024
    try: year_val = int(release_date[:4])
    except: pass

    title = attr.get("name") or f"官方影像_{mv_id}"
    genre_names = attr.get("genreNames") or ["Video"]
    video_url = attr.get("url") or f"https://music.apple.com/{apple_api.storefront}/music-video/{mv_id}"
    cover_id = vido_id if pic_url else (formatted_artist_id if artist_id != "0" else vido_id)

    res = {
        "id": vido_id,
        "parent": album_id,
        "albumId": album_id,
        "isDir": False, "isVideo": True, "hasVideo": True,
        "title": title, "name": title,
        "album": "★ Videos ★", "artist": artist_name,
        "artistId": formatted_artist_id,
        "albumArtist": album_artist, "albumArtistId": formatted_artist_id,
        "coverArt": cover_id,
        "track": track_num, "trackNumber": track_num, "discNumber": 1,
        "duration": dur_sec, "year": year_val, "releaseDate": release_date,
        "created": f"{release_date}T00:00:00Z",
        "path": video_url,
        "contentType": "video/mp4", "mimeType": "video/mp4", "suffix": "mp4",
        "type": "video", "mediaType": "Video", "bitRate": video_metrics["bitRate"],
        "size": video_metrics["size"],
        "originalWidth": video_metrics["width"],
        "originalHeight": video_metrics["height"],
        "genre": genre_names[0]
    }

    res["genres"] = [{"id": hashlib.md5(g.encode('utf-8')).hexdigest()[:16], "name": g} for g in genre_names]
    res["tags"] = {
        "disctotal": ["1"],
        "genre": genre_names
    }

    if attr.get("contentRating") == "explicit":
        res["explicit"] = True
        res["rtng"] = 1
        res["parentalWarning"] = True
        res["explicitStatus"] = "e"
        res["explicitstatus"] = "e"

    if attr.get("isrc"):
        res["isrc"] = str(attr.get("isrc"))

    return res

def get_current_user(request: Request) -> str:
    u = request.query_params.get("u")
    if u: return u
    
    def extract_jwt(token: str):
        if not token: return None
        token = token.replace('"', '').replace("'", "").strip()
        if token.lower().startswith("bearer "): 
            token = token[7:].strip()
        if "." not in token: return None
        try:
            payload_b64 = token.split(".")[1]
            payload_b64 += "=" * ((4 - len(payload_b64) % 4) % 4)
            payload = json.loads(base64.urlsafe_b64decode(payload_b64).decode("utf-8"))
            return payload.get("username") or payload.get("sub") or payload.get("id")
        except: return None
        
    auth_header = request.headers.get("authorization")
    if auth_header:
        if auth_header.lower().startswith("basic "):
            try:
                u_val, _ = base64.b64decode(auth_header[6:]).decode("utf-8").split(":", 1)
                return u_val
            except: pass
        elif auth_header.lower().startswith("bearer "):
            username = extract_jwt(auth_header)
            if username: return username
            
    x_nd_token = request.headers.get("x-nd-authorization")
    if x_nd_token:
        if x_nd_token.lower().startswith("basic "):
            try:
                u_val, _ = base64.b64decode(x_nd_token[6:]).decode("utf-8").split(":", 1)
                return u_val
            except: pass
        username = extract_jwt(x_nd_token)
        if username: return username

    jwt_cookie = request.cookies.get("jwt")
    if jwt_cookie:
        username = extract_jwt(jwt_cookie)
        if username: return username
        
    jwt_query = request.query_params.get("jwt")
    if jwt_query:
        username = extract_jwt(jwt_query)
        if username: return username
        
    return ""

async def proxy_image(url: str, fallback_url: str, request: Request):
    is_fallback = not (url and url.startswith("http")) or url == fallback_url
    target_url = url if (url and url.startswith("http")) else fallback_url
    if not target_url: return Response(status_code=404)
    target_url = target_url.replace("http://", "https://")
    if not is_fallback and "mzstatic.com" in target_url:
        raw_size = request.query_params.get("size")
        if raw_size:
            m_sz = re.search(r'\d+', str(raw_size))
            if m_sz:
                sz = min(max(int(m_sz.group(0)), 100), 1200)
                target_url = re.sub(
                    r'/\d+x\d+(?=[a-zA-Z0-9-]*\.(?:jpg|jpeg|png|webp)(?:\?|$))',
                    f'/{sz}x{sz}',
                    target_url
                )
    cache_headers = (
        {"Cache-Control": "no-store, no-cache, must-revalidate"}
        if is_fallback else
        {
            "Cache-Control": "public, max-age=31536000",
            "Expires": "Thu, 31 Dec 2037 23:55:55 GMT"
        }
    )

    if ".m3u8" in target_url.lower():
        tmp_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tmp")
        os.makedirs(tmp_dir, exist_ok=True)
        out_jpg = os.path.join(tmp_dir, f"cover_m3u8_{hashlib.md5(target_url.encode('utf-8')).hexdigest()[:16]}.jpg")
        if not (os.path.exists(out_jpg) and os.path.getsize(out_jpg) > 0):
            ffmpeg_bin = shutil.which("ffmpeg")
            if ffmpeg_bin:
                cmd = [
                    ffmpeg_bin, "-y", "-loglevel", "error",
                    "-i", target_url,
                    "-frames:v", "1", "-q:v", "2",
                    out_jpg
                ]
                try:
                    await asyncio.to_thread(subprocess.run, cmd, capture_output=True, timeout=15)
                except Exception:
                    pass
        if os.path.exists(out_jpg) and os.path.getsize(out_jpg) > 0:
            return FileResponse(out_jpg, media_type="image/jpeg", headers=cache_headers)
        target_url = fallback_url.replace("http://", "https://")
        cache_headers = {"Cache-Control": "no-store, no-cache, must-revalidate"}
    
    client_name = request.query_params.get("c", "").lower()
    if "amcfy" in client_name or "arrow" in client_name:
        try:
            res_obj = await http_client.get(target_url)
            return Response(
                content=res_obj.content, 
                media_type="image/jpeg",
                headers=cache_headers
            )
        except: pass

    return RedirectResponse(url=target_url, status_code=302, headers=cache_headers)       
        
_USER_FILE_CACHE = {"mtime": -1.0, "users": {}}

def _load_users_map() -> Dict[str, str]:
    user_file = "user.txt"
    if not os.path.exists(user_file):
        return {}
    try:
        mtime = os.path.getmtime(user_file)
        if mtime != _USER_FILE_CACHE["mtime"]:
            users = {}
            with open(user_file, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or ":" not in line:
                        continue
                    u, p = line.split(":", 1)
                    users[u] = p
            _USER_FILE_CACHE["mtime"] = mtime
            _USER_FILE_CACHE["users"] = users
        return _USER_FILE_CACHE["users"]
    except Exception:
        return {}

def verify_user(username: str, password: str = None, token: str = None, salt: str = None) -> bool:
    if not username:
        return False
    users = _load_users_map()
    if not users:
        return False
    p = users.get(username)
    if p is None:
        return False
    if not password and not token and not salt:
        return True
    if password:
        if p == password:
            return True
        if password.startswith("enc:"):
            try:
                if p == bytes.fromhex(password[4:]).decode("utf-8"):
                    return True
            except Exception:
                pass
    if token and salt:
        expected_token = hashlib.md5((p + salt).encode("utf-8")).hexdigest()
        if expected_token == token:
            return True
    return False

def _parse_range_header(range_header: Optional[str], total_size: int) -> Tuple[int, int, bool, bool]:
    start_byte = 0
    end_byte = total_size - 1
    is_partial = False
    if range_header and total_size > 0:
        r_str = range_header.strip()
        m_std = re.match(r"bytes=(\d+)-(\d*)", r_str)
        m_suf = re.match(r"bytes=-(\d+)", r_str)
        if m_std:
            start_byte = int(m_std.group(1))
            if m_std.group(2):
                end_byte = min(int(m_std.group(2)), total_size - 1)
            is_partial = True
        elif m_suf:
            suffix_len = int(m_suf.group(1))
            start_byte = max(total_size - suffix_len, 0)
            end_byte = total_size - 1
            is_partial = True
        if is_partial and (start_byte >= total_size or start_byte > end_byte):
            return start_byte, end_byte, True, False
    return start_byte, end_byte, is_partial, True

request_var = contextvars.ContextVar("request", default=None)

def format_subsonic_video_item(apple_video: dict, album_id: str = "videos", track_num: int = 1, current_user: str = "") -> dict:
    attr = apple_video.get("attributes", {})
    rels = apple_video.get("relationships", {})
    mv_id = str(apple_video.get("id", ""))
    vido_id = f"vido_{mv_id}"

    raw_art_url = attr.get("artwork", {}).get("url", "")
    pic_url = apple_api.format_artwork(raw_art_url)
    if pic_url:
        NAVIDROME_COVER_MAP[vido_id] = pic_url
        NAVIDROME_COVER_MAP[f"video_{mv_id}"] = pic_url
        NAVIDROME_COVER_MAP[mv_id] = pic_url

    artist_name = attr.get("artistName") or "Unknown Artist"
    artist_id = "0"
    artists_data = rels.get("artists", {}).get("data", [])
    if artists_data:
        artist_id = str(artists_data[0].get("id", "0"))
    formatted_artist_id = f"artist_{artist_id}" if artist_id != "0" else f"artist_name_{urllib.parse.quote(artist_name)}"

    dur_sec = int(attr.get("durationInMillis", 0)) // 1000
    video_metrics = stream_engine.estimate_video_metrics(mv_id, attr)
    release_date = str(attr.get("releaseDate") or "2024-01-01")[:10]
    year_val = 2024
    try:
        year_val = int(release_date[:4])
    except Exception:
        pass

    title = attr.get("name") or f"官方影像_{mv_id}"
    genre_names = attr.get("genreNames") or ["Video"]

    item = {
        "id": vido_id,
        "parent": album_id,
        "isDir": False,
        "title": title,
        "name": title,
        "album": "★ Videos ★",
        "albumId": album_id,
        "artist": artist_name,
        "artistId": formatted_artist_id,
        "track": track_num,
        "year": year_val,
        "genre": genre_names[0],
        "coverArt": vido_id,
        "size": video_metrics["size"],
        "contentType": "video/mp4",
        "suffix": "mp4",
        "duration": dur_sec,
        "bitRate": video_metrics["bitRate"],
        "path": f"videos/{artist_name}/{title}.mp4",
        "isVideo": True,
        "originalWidth": video_metrics["width"],
        "originalHeight": video_metrics["height"],
        "created": f"{release_date}T00:00:00Z",
        "type": "video"
    }

    if attr.get("contentRating") == "explicit":
        item["explicitStatus"] = "e"

    if current_user:
        user_stars = GLOBAL_STARRED_CACHE.get(current_user, {})
        if vido_id in user_stars or mv_id in user_stars or f"video_{mv_id}" in user_stars:
            item["starred"] = "2026-01-01T00:00:00.000Z"
        user_ratings = GLOBAL_RATING_CACHE.get(current_user, {})
        rating = user_ratings.get(vido_id) or user_ratings.get(mv_id) or user_ratings.get(f"video_{mv_id}")
        if rating is not None:
            item["userRating"] = rating

    return item

@app.middleware("http")
async def global_auth_middleware(request: Request, call_next):
    request_var.set(request)
    
    origin = request.headers.get("origin", "*")
    req_headers = request.headers.get("access-control-request-headers", "Authorization, Content-Type, Accept, Origin, User-Agent, X-Nd-Authorization, X-Requested-With, Range")
    
    if request.method == "OPTIONS":
        return Response(status_code=200, headers={
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
            "Access-Control-Allow-Headers": req_headers,
            "Access-Control-Allow-Credentials": "true",
            "Access-Control-Max-Age": "86400"
        })

    is_lyrics_req = "lyric" in request.url.path.lower()
    if is_lyrics_req:
        print(f"\n================ 歌词请求拦截 ================")
        print(f"📡 [Req] {request.method} {request.url}")
        print(f"🔍 [Query Params] {request.query_params}")
    
    response = await call_next(request)
    
    if is_lyrics_req:
        print(f"📦 [Res Status] {response.status_code}")
        content_length = response.headers.get('content-length')
        print(f"📏 [Res Length] {content_length} bytes")
        print(f"===========================================\n")

    response.headers["Access-Control-Allow-Origin"] = origin
    response.headers["Access-Control-Allow-Credentials"] = "true"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = req_headers
    
    return response

def dict_to_subsonic_xml(d: dict) -> str:
    def build_node(key, val):
        if isinstance(val, dict):
            attrs, children = [], []
            for k, v in val.items():
                if isinstance(v, (dict, list)): children.append(build_node(k, v))
                elif v is not None:
                    if isinstance(v, bool): v = str(v).lower()
                    attrs.append(f'{k}="{saxutils.escape(str(v))}"')
            attr_str = " " + " ".join(attrs) if attrs else ""
            child_str = "".join(children)
            if key == "subsonic-response" and "xmlns" not in attr_str:
                attr_str = ' xmlns="http://subsonic.org/restapi"' + attr_str
            if child_str: return f"<{key}{attr_str}>{child_str}</{key}>"
            else: return f"<{key}{attr_str}/>"
        elif isinstance(val, list):
            return "".join([build_node(key, item) for item in val])
        else:
            return f"<{key}>{saxutils.escape(str(val))}</{key}>"
    root_key = list(d.keys())[0]
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + build_node(root_key, d[root_key])

def build_subsonic_response(data: dict = None, error: dict = None, fmt: str = None):
    response_dict = {
        "subsonic-response": {
            "status": "ok" if not error else "failed",
            "version": "1.16.1",
            "type": "Apple Bridge",         
            "serverVersion": "0.1",   
            "openSubsonic": True         
        }
    }
    if error: response_dict["subsonic-response"]["error"] = error
    if data: response_dict["subsonic-response"].update(data)

    req = request_var.get()
    is_json = False
    
    if fmt == "json":
        is_json = True
    elif req:
        req_f = req.query_params.get("f")
        if req_f == "json":
            is_json = True
        elif req_f != "xml" and "application/json" in req.headers.get("accept", "").lower():
            is_json = True
            
    if not is_json:
        xml_str = dict_to_subsonic_xml(response_dict)
        return Response(content=xml_str, media_type="application/xml")
        
    return JSONResponse(content=response_dict)

@app.post("/auth/login")
async def subsonic_login(request: Request):
    username = ""
    password = ""
    try:
        body = await request.json()
        username = body.get("username", "")
        password = body.get("password", "")
    except:
        username = request.query_params.get("u", "")
        password = request.query_params.get("p", "")
        
    if not verify_user(username, password=password):
        return Response(content=json.dumps({"error": "Unauthorized"}), status_code=401, media_type="application/json")
        
    import time, json, base64, hmac, hashlib
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "id": username,
        "username": username,
        "isAdmin": True,
        "iat": int(time.time()),
        "exp": int(time.time()) + 86400 * 365 
    }
    header_b64 = base64.urlsafe_b64encode(json.dumps(header, separators=(',', ':')).encode()).decode("utf-8").rstrip("=")
    payload_b64 = base64.urlsafe_b64encode(json.dumps(payload, separators=(',', ':')).encode()).decode("utf-8").rstrip("=")
    msg = f"{header_b64}.{payload_b64}"
    sig = hmac.new(b"apple_music_dummy_secret_666", msg.encode(), hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).decode("utf-8").rstrip("=")
    jwt_token = f"{msg}.{sig_b64}"
    
    salt = hashlib.md5(f"{username}:{time.time()}".encode("utf-8")).hexdigest()[:6]
    subsonic_token = hashlib.md5((password + salt).encode("utf-8")).hexdigest()

    return {
        "id": username,
        "username": username,
        "name": username,
        "email": f"{username}@apple.local",
        "isAdmin": True,
        "token": jwt_token,
        "subsonicSalt": salt,
        "subsonicToken": subsonic_token
    }

@app.api_route("/rest/getUser", methods=["GET", "POST"])
@app.api_route("/rest/getUser.view", methods=["GET", "POST"])
async def sub_get_user(request: Request):
    u = request.query_params.get("username") or request.query_params.get("u") or get_current_user(request) or "admin"
    return build_subsonic_response({
        "user": {
            "username": u,
            "email": f"{u}@bridge.local",
            "scrobblingEnabled": True,
            "adminRole": True,
            "settingsRole": True,
            "downloadRole": True,
            "uploadRole": True,
            "playlistRole": True,
            "coverArtRole": True,
            "commentRole": True,
            "podcastRole": True,
            "streamRole": True,
            "jukeboxRole": True,
            "shareRole": True
        }
    })

@app.api_route("/rest/ping", methods=["GET", "POST"])
@app.api_route("/rest/ping.view", methods=["GET", "POST"])
async def ping(request: Request): return build_subsonic_response()

@app.api_route("/rest/getLicense", methods=["GET", "POST"])
@app.api_route("/rest/getLicense.view", methods=["GET", "POST"])
async def get_license(request: Request):
    return build_subsonic_response({"license": {"valid": True, "email": "user@example.com", "licenseExpires": "2099-12-31T23:59:59"}})

@app.api_route("/rest/getMusicFolders", methods=["GET", "POST"])
@app.api_route("/rest/getMusicFolders.view", methods=["GET", "POST"])
async def sub_get_music_folders(request: Request):
    return build_subsonic_response({"musicFolders": {"musicFolder": [{"id": 1, "name": "Apple Music"}]}})

@app.api_route("/rest/getArtists", methods=["GET", "POST"])
@app.api_route("/rest/getArtists.view", methods=["GET", "POST"])
@app.api_route("/rest/getIndexes", methods=["GET", "POST"])
@app.api_route("/rest/getIndexes.view", methods=["GET", "POST"])
async def get_artists_and_indexes(request: Request):
    virtual_list = build_subsonic_virtual_artists()
    index_nodes = [{"name": "#", "artist": virtual_list}] if virtual_list else []
    if "getIndexes" in str(request.url):
        return build_subsonic_response({"indexes": {"ignoredArticles": "The", "lastModified": int(time.time() * 1000), "index": index_nodes}})
    else:
        return build_subsonic_response({"artists": {"ignoredArticles": "The", "index": index_nodes}})

async def _extract_subsonic_params(request: Request) -> Dict[str, List[str]]:
    merged: Dict[str, List[str]] = {}
    for k, v in request.query_params.multi_items():
        merged.setdefault(k, []).append(str(v))
    if request.method == "POST":
        try:
            ct = (request.headers.get("content-type") or "").lower()
            if "application/json" in ct:
                body = await request.json()
                if isinstance(body, dict):
                    for k, v in body.items():
                        if v is None:
                            continue
                        if isinstance(v, list):
                            for item in v:
                                if item is not None:
                                    merged.setdefault(k, []).append(str(item))
                        else:
                            merged.setdefault(k, []).append(str(v))
            elif "application/x-www-form-urlencoded" in ct or "multipart/form-data" in ct:
                form = await request.form()
                for k, v in form.multi_items():
                    merged.setdefault(k, []).append(str(v))
            else:
                raw_body = (await request.body()).decode("utf-8", errors="ignore").strip()
                if raw_body:
                    if raw_body.startswith("{"):
                        body = json.loads(raw_body)
                        if isinstance(body, dict):
                            for k, v in body.items():
                                if v is None:
                                    continue
                                if isinstance(v, list):
                                    for item in v:
                                        if item is not None:
                                            merged.setdefault(k, []).append(str(item))
                                else:
                                    merged.setdefault(k, []).append(str(v))
                    else:
                        for k, v in urllib.parse.parse_qsl(raw_body, keep_blank_values=False):
                            merged.setdefault(k, []).append(str(v))
        except Exception:
            pass
    return merged

@app.api_route("/rest/getAlbumList2", methods=["GET", "POST"])
@app.api_route("/rest/getAlbumList2.view", methods=["GET", "POST"])
async def get_album_list2(request: Request):
    params = await _extract_subsonic_params(request)
    fmt = (params.get("f") or [""])[0] or None
    try:
        size = int((params.get("size") or ["20"])[0])
        offset = int((params.get("offset") or ["0"])[0])
        list_type = (params.get("type") or [""])[0]
        genre_param = (params.get("genre") or [""])[0]
        
        genre_video_album_node = None
        if list_type == "byGenre" and genre_param:
            content = await apple_api.get_genre_content(genre_param)
            classical_albums = content.get("albums") or []
            genre_videos_raw = content.get("videos") or []
            curator_id = content.get("curator_id") or ""
            genre_name = content.get("name") or genre_param
            if genre_videos_raw and curator_id:
                virtual_mv_genre_id = f"virtual_mv_genre_{curator_id}"
                v_pic = ""
                for v in genre_videos_raw:
                    v_pic = apple_api.format_artwork(v.get("attributes", {}).get("artwork", {}).get("url", ""))
                    if v_pic:
                        break
                if not v_pic:
                    v_pic = content.get("cover") or ""
                if v_pic:
                    NAVIDROME_COVER_MAP[virtual_mv_genre_id] = v_pic
                genre_video_album_node = {
                    "id": virtual_mv_genre_id, "name": "★ Videos ★", "artist": genre_name,
                    "artistId": "0", "coverArt": virtual_mv_genre_id,
                    "songCount": len(genre_videos_raw),
                    "duration": sum(int(v.get("attributes", {}).get("durationInMillis", 0)) // 1000 for v in genre_videos_raw),
                    "created": "2099-01-01T00:00:00.000Z", "year": 2099, "releaseDate": "2099-01-01",
                    "releaseType": "album"
                }
        else:
            classical_albums = await apple_api.get_top_100_albums()
        total_len = len(classical_albums) + (1 if genre_video_album_node else 0)
        subsonic_albums = []
        if genre_video_album_node:
            if offset == 0:
                subsonic_albums.append(genre_video_album_node)
                sliced_items = classical_albums[0 : max(size - 1, 0)]
            else:
                sliced_items = classical_albums[offset - 1 : offset - 1 + size]
        else:
            sliced_items = classical_albums[offset : offset + size]
        
        import urllib.parse
        for al in sliced_items:
            attr = al.get("attributes", {})
            al_id = str(al["id"])
            pic_url = apple_api.format_artwork(attr.get("artwork", {}).get("url", ""))
            if pic_url: NAVIDROME_COVER_MAP[al_id] = pic_url
            
            rels = al.get("relationships", {})
            artist_name = attr.get("artistName", "Unknown")
            parsed_artists = apple_api.parse_artists(
                artist_name,
                rels.get("artists", {}).get("data", []),
                artist_url=attr.get("artistUrl", "")
            )
            formatted_artist_id = parsed_artists[0]["id"] if parsed_artists else "0"
                
            release_date = str(attr.get("releaseDate") or "2024-01-01")[:10]
            year_val = 2024
            try:
                year_val = int(release_date[:4])
            except Exception:
                pass

            album_name = str(attr.get("name") or "Unknown")
            track_count = int(attr.get("trackCount") or 1)
            is_single = bool(attr.get("isSingle", False))

            release_type = "album"
            if " - EP" in album_name or album_name.endswith(" EP"):
                release_type = "ep"
            elif " - Single" in album_name or album_name.endswith(" Single") or is_single:
                if track_count >= 2:
                    release_type = "ep"
                else:
                    release_type = "single"

            subsonic_albums.append({
                "id": al_id, "name": album_name, "artist": artist_name,
                "artistId": formatted_artist_id,
                "displayArtist": artist_name,
                "artists": [dict(a) for a in parsed_artists],
                "albumArtists": [dict(a) for a in parsed_artists],
                "coverArt": al_id, "songCount": track_count,
                "created": f"{release_date}T00:00:00.000Z", "year": year_val, "releaseDate": release_date,
                "releaseType": release_type
            })

        await apple_api.enrich_artists_ids(subsonic_albums, wait_timeout=0.0)
        return build_subsonic_response({
            "albumList2": {
                "album": subsonic_albums,
                "itemCount": total_len
            }
        }, fmt=fmt)
    except Exception as e:
        return build_subsonic_response(error={"code": 0, "message": str(e)}, fmt=fmt)
    

@app.api_route("/rest/getScanStatus", methods=["GET", "POST"])
@app.api_route("/rest/getScanStatus.view", methods=["GET", "POST"])
async def sub_get_scan_status(request: Request):
    try:
        classical_albums = await apple_api.get_top_100_albums()
        total_albums = len(classical_albums)
    except:
        total_albums = 100
        
    return build_subsonic_response({
        "scanStatus": {
            "scanning": False, 
            "count": total_albums * 10,
            "albumCount": total_albums,
            "artistCount": total_albums,
            "folderCount": 1,
            "lastScan": "2026-01-01T00:00:00.000Z" 
        }
    })

GLOBAL_STARRED_CACHE = db.load_all_stars()
GLOBAL_RATING_CACHE = db.load_all_ratings()

@app.api_route("/rest/star", methods=["GET", "POST"])
@app.api_route("/rest/star.view", methods=["GET", "POST"])
async def star_item(request: Request):
    params = await _extract_subsonic_params(request)
    fmt = (params.get("f") or [""])[0] or None
    u = (params.get("u") or [""])[0] or get_current_user(request)
    if u not in GLOBAL_STARRED_CACHE:
        GLOBAL_STARRED_CACHE[u] = {}

    for v in params.get("id", []):
        if not v:
            continue
        v_str = str(v).strip()
        base_id = v_str.split("_ctx_")[0] if "_ctx_" in v_str else v_str
        item_type = "song"
        if is_video_id(base_id):
            item_type = "song"
        elif "artist" in base_id or base_id.startswith("virtual_artist_"):
            item_type = "artist"
        elif "album" in base_id or base_id.startswith(("al-", "apple_pl_", "virtual_mv_room_", "similar-")):
            item_type = "album"
        else:
            real_id = re.sub(r'\D', '', base_id)
            if real_id:
                try:
                    s = await apple_api.get_song_detail(real_id)
                    if not s or "attributes" not in s:
                        item_type = "album"
                except Exception:
                    item_type = "album"
        GLOBAL_STARRED_CACHE[u][base_id] = item_type
        db.add_star(base_id, item_type, u)

    for v in params.get("albumId", []):
        if not v:
            continue
        v_str = str(v).strip()
        base_id = v_str.split("_ctx_")[0] if "_ctx_" in v_str else v_str
        GLOBAL_STARRED_CACHE[u][base_id] = "album"
        db.add_star(base_id, "album", u)

    for v in params.get("artistId", []):
        if not v:
            continue
        v_str = str(v).strip()
        GLOBAL_STARRED_CACHE[u][v_str] = "artist"
        db.add_star(v_str, "artist", u)

    return build_subsonic_response(fmt=fmt)

@app.api_route("/rest/unstar", methods=["GET", "POST"])
@app.api_route("/rest/unstar.view", methods=["GET", "POST"])
async def unstar_item(request: Request):
    params = await _extract_subsonic_params(request)
    fmt = (params.get("f") or [""])[0] or None
    u = (params.get("u") or [""])[0] or get_current_user(request)
    if u not in GLOBAL_STARRED_CACHE:
        GLOBAL_STARRED_CACHE[u] = {}

    for key in ["id", "albumId", "artistId"]:
        for v in params.get(key, []):
            if not v:
                continue
            target_id = str(v).strip()
            clean_target = target_id.split("_ctx_")[0] if "_ctx_" in target_id else target_id
            num_target = re.sub(r'\D', '', clean_target) if clean_target.startswith("artist_") else ""

            keys_to_delete = []
            for k in list(GLOBAL_STARRED_CACHE[u].keys()):
                clean_k = k.split("_ctx_")[0] if "_ctx_" in k else k
                if (
                    k == target_id
                    or clean_k == target_id
                    or clean_k == clean_target
                    or (num_target and clean_k == num_target)
                    or (k.startswith("artist_") and re.sub(r'\D', '', k) == clean_target)
                ):
                    keys_to_delete.append(k)

            for k in keys_to_delete:
                GLOBAL_STARRED_CACHE[u].pop(k, None)
                db.remove_star(k, u)
            if target_id not in keys_to_delete:
                db.remove_star(target_id, u)
            if clean_target != target_id and clean_target not in keys_to_delete:
                db.remove_star(clean_target, u)

    return build_subsonic_response(fmt=fmt)

@app.api_route("/rest/setRating", methods=["GET", "POST"])
@app.api_route("/rest/setRating.view", methods=["GET", "POST"])
async def set_rating_item(request: Request):
    params = await _extract_subsonic_params(request)
    fmt = (params.get("f") or [""])[0] or None
    u = (params.get("u") or [""])[0] or get_current_user(request)
    if u not in GLOBAL_RATING_CACHE:
        GLOBAL_RATING_CACHE[u] = {}

    item_id = (params.get("id") or [""])[0].strip()
    rating_raw = (params.get("rating") or [None])[0]
    if item_id and rating_raw is not None and str(rating_raw).strip() != "":
        try:
            rating_val = max(0, min(5, int(rating_raw)))
        except Exception:
            return build_subsonic_response(error={"code": 10, "message": "Invalid rating."}, fmt=fmt)
        clean_id = item_id.split("_ctx_")[0] if "_ctx_" in item_id else item_id
        if rating_val == 0:
            keys_to_clear = []
            for k in list(GLOBAL_RATING_CACHE[u].keys()):
                clean_k = k.split("_ctx_")[0] if "_ctx_" in k else k
                if k == item_id or clean_k == clean_id:
                    keys_to_clear.append(k)
            for k in keys_to_clear:
                GLOBAL_RATING_CACHE[u].pop(k, None)
                db.set_rating(k, 0, u)
            db.set_rating(clean_id, 0, u)
        else:
            GLOBAL_RATING_CACHE[u][clean_id] = rating_val
            db.set_rating(clean_id, rating_val, u)

    return build_subsonic_response(fmt=fmt)

SCROBBLE_DEDUPE_CACHE = {}
USER_LAST_PLAYED_CACHE = {}

def sign_lastfm_request(params: dict, secret: str) -> str:
    sig_str = "".join([f"{k}{params[k]}" for k in sorted(params.keys())]) + secret
    return hashlib.md5(sig_str.encode('utf-8')).hexdigest()

async def submit_listenbrainz(artist: str, title: str, album: str, timestamp: int, is_now_playing: bool = False):
    clean_artist = str(artist).strip()
    clean_track = str(title).strip()
    
    cache_key = f"lb_{clean_artist}_{clean_track}"
    
    if not is_now_playing:
        current_server_time = int(time.time())
        last_success = SCROBBLE_DEDUPE_CACHE.get(cache_key)
        if last_success and (current_server_time - last_success < 120):
            #print(f"🛑 [SCROBBLE DEBUG] ListenBrainz 防抖拦截: 120秒内已成功上报过 [{clean_track}]，丢弃重复刷屏。")
            return

    action_name = "正在播放(Now Playing)" if is_now_playing else "正式打卡(Scrobble)"
    print(f"⭐ [SCROBBLE DEBUG] 开始向 ListenBrainz 提交[{action_name}]: {clean_artist} - {clean_track}")
    
    conf = SCROBBLE_CONF.get("listenbrainz", {})
    if not conf.get("enable") or not conf.get("token"): return

    listen_type = "playing_now" if is_now_playing else "single"
    headers = {
        "Authorization": f"Token {conf['token']}",
        "Content-Type": "application/json"
    }
    
    track_meta = {
        "artist_name": clean_artist,
        "track_name": clean_track,
        "additional_info": {"listening_from": "AppleMusic Bridge"}
    }
    
    clean_album = str(album).strip() if album else ""
    if clean_album and clean_album.lower() not in ["none", "unknown", "unknown album", ""]:
        track_meta["release_name"] = clean_album

    payload_item = {"track_metadata": track_meta}
    
    if not is_now_playing:
        current_ts = int(time.time())
        final_ts = timestamp if timestamp <= current_ts else current_ts
        final_ts -= 5
        payload_item["listened_at"] = final_ts

    payload = {
        "listen_type": listen_type,
        "payload": [payload_item]
    }

    try:
        res = await http_client.post("https://api.listenbrainz.org/1/submit-listens", json=payload, headers=headers, timeout=8.0)
        if res.status_code in (200, 201):
            print(f"✅ [SCROBBLE DEBUG] ListenBrainz 同步成功: {clean_artist} - {clean_track} ({listen_type})")
            if not is_now_playing:
                SCROBBLE_DEDUPE_CACHE[cache_key] = int(time.time())
    except Exception:
        pass

async def submit_lastfm(artist: str, title: str, album: str, timestamp: int, is_now_playing: bool = False):
    clean_artist = str(artist).strip()
    clean_track = str(title).strip()
    
    cache_key = f"lfm_{clean_artist}_{clean_track}"
    
    if not is_now_playing:
        current_server_time = int(time.time())
        last_success = SCROBBLE_DEDUPE_CACHE.get(cache_key)
        if last_success and (current_server_time - last_success < 120):
            return

    action_name = "正在播放(Now Playing)" if is_now_playing else "正式打卡(Scrobble)"
    print(f"⭐ [SCROBBLE DEBUG] 开始向 Last.fm 提交[{action_name}]: {clean_artist} - {clean_track}")
    
    conf = SCROBBLE_CONF.get("lastfm", {})
    if not conf.get("enable") or not conf.get("api_key"): return

    api_key, api_secret, sk = conf["api_key"], conf["api_secret"], conf.get("session_key")

    if not sk and conf.get("username") and conf.get("password"):
        print("⭐ [Last.fm] 正在换取 Session Key...")
        auth_params = {"method": "auth.getMobileSession", "username": conf["username"], "password": conf["password"], "api_key": api_key}
        auth_params["api_sig"] = sign_lastfm_request(auth_params, api_secret)
        auth_params["format"] = "json"
        try:
            res = await http_client.post("https://ws.audioscrobbler.com/2.0/", data=auth_params, timeout=8.0)
            sk = res.json().get("session", {}).get("key")
            if sk:
                SCROBBLE_CONF["lastfm"]["session_key"] = sk
                print(f"⭐ [Last.fm] Session Key 获取成功，请填入 config.yaml: {sk}")
        except Exception:
            return
    if not sk: return

    method = "track.updateNowPlaying" if is_now_playing else "track.scrobble"
    params = {"method": method, "api_key": api_key, "sk": sk, "artist": clean_artist, "track": clean_track}
    
    clean_album = str(album).strip() if album else ""
    if clean_album and clean_album.lower() not in ["none", "unknown", "unknown album", ""]:
        params["album"] = clean_album
        
    if not is_now_playing: 
        current_ts = int(time.time())
        final_ts = timestamp if timestamp <= current_ts else current_ts
        params["timestamp"] = str(final_ts)
        
    params["api_sig"] = sign_lastfm_request(params, api_secret)
    params["format"] = "json"

    try:
        res = await http_client.post("https://ws.audioscrobbler.com/2.0/", data=params, timeout=8.0)
        if res.status_code == 200:
            print(f"✅ [SCROBBLE DEBUG] Last.fm 同步成功: {clean_artist} - {clean_track} ({method})")
            if not is_now_playing:
                SCROBBLE_DEDUPE_CACHE[cache_key] = int(time.time())
    except Exception:
        pass


@app.api_route("/rest/scrobble", methods=["GET", "POST"])
@app.api_route("/rest/scrobble.view", methods=["GET", "POST"])
async def scrobble(request: Request, background_tasks: BackgroundTasks):
    ids = request.query_params.getlist("id")
    times = request.query_params.getlist("time")
    u = request.query_params.get("u")
    raw_sub = request.query_params.get("submission", "")
    fmt = request.query_params.get("f", "")
    
    if request.method == "POST":
        try:
            content_type = request.headers.get("content-type", "")
            if "application/json" in content_type:
                body = await request.json()
                if not ids: 
                    val = body.get("id")
                    ids = val if isinstance(val, list) else [val] if val else []
                if not times:
                    val = body.get("time")
                    times = val if isinstance(val, list) else [val] if val else []
                u = u or body.get("u")
                raw_sub = raw_sub or body.get("submission", "")
                fmt = fmt or body.get("f", "")
            elif "form" in content_type:
                form = await request.form()
                if not ids: ids = form.getlist("id")
                if not times: times = form.getlist("time")
                u = u or form.get("u")
                raw_sub = raw_sub or form.get("submission", "")
                fmt = fmt or form.get("f", "")
        except: pass

    clean_u = u.split('?')[0].split('&')[0] if u else "unknown"
    client_intent = str(raw_sub).lower()
    
    if not ids or not SCROBBLE_CONF.get("enable"):
        return build_subsonic_response(fmt=fmt)

    song_id = str(ids[0])

    if client_intent == "true":
        if USER_LAST_PLAYED_CACHE.get(clean_u) == song_id:
            USER_LAST_PLAYED_CACHE[clean_u] = None
            return build_subsonic_response(fmt=fmt)
        else:
            pass
    else:
        USER_LAST_PLAYED_CACHE[clean_u] = song_id

    async def process_scrobble():
        for i, current_id in enumerate(ids):
            try:
                if is_video_id(current_id):
                    continue
                    
                real_id = re.sub(r'\D', '', str(current_id))
                if not real_id: continue
                
                req_time = times[i] if i < len(times) else None
                try:
                    timestamp = int(req_time) // 1000 if req_time else int(time.time())
                except:
                    timestamp = int(time.time())

                song_data = await apple_api.get_song_detail(real_id)
                attr = song_data.get("attributes", {})
                
                title = attr.get("name", "Unknown Title")
                artist = attr.get("artistName", "Unknown Artist")
                album = attr.get("albumName", "Unknown Album")
                
                if title and title != "Unknown Title" and artist != "Unknown Artist":
                    force_is_now_playing = False
                    
                    await asyncio.gather(
                        submit_listenbrainz(artist, title, album, timestamp, force_is_now_playing),
                        submit_lastfm(artist, title, album, timestamp, force_is_now_playing)
                    )
            except Exception as e: pass

    background_tasks.add_task(process_scrobble)
    return build_subsonic_response(fmt=fmt)

@app.api_route("/rest/getGenres", methods=["GET", "POST"])
@app.api_route("/rest/getGenres.view", methods=["GET", "POST"])
async def get_genres(request: Request):
    raw_genres = await apple_api.get_genres()
    if not raw_genres:
        return build_subsonic_response({
            "genres": {"genre": [{"value": "Apple Music", "songCount": 999, "albumCount": 999}]}
        })
    return build_subsonic_response({
        "genres": {"genre": [{"value": g["name"], "songCount": 999, "albumCount": 999} for g in raw_genres]}
    })

@app.api_route("/rest/getSongsByGenre", methods=["GET", "POST"])
@app.api_route("/rest/getSongsByGenre.view", methods=["GET", "POST"])
async def get_songs_by_genre(request: Request):
    genre_param = request.query_params.get("genre", "").strip()
    try:
        count = max(int(request.query_params.get("count", 20)), 1)
    except Exception:
        count = 20
    try:
        offset = max(int(request.query_params.get("offset", 0)), 0)
    except Exception:
        offset = 0
    if not genre_param:
        return build_subsonic_response({"songsByGenre": {"song": []}})
    content, raw_songs = await asyncio.gather(
        apple_api.get_genre_content(genre_param),
        apple_api.get_genre_songs(genre_param, limit=offset + count)
    )
    curator_id = content.get("curator_id") or ""
    mv_album_id = f"virtual_mv_genre_{curator_id}" if curator_id else "video_album_0"
    videos_raw = content.get("videos") or []
    mapped_all = [
        map_apple_video(v, album_id=mv_album_id, track_num=idx + 1)
        for idx, v in enumerate(videos_raw)
    ]
    mapped_all.extend(map_apple_song(s, request=request) for s in raw_songs)
    sliced_songs = mapped_all[offset:offset + count]
    await apple_api.enrich_artists_ids(sliced_songs, wait_timeout=0.0)
    return build_subsonic_response({"songsByGenre": {"song": sliced_songs}})

@app.api_route("/rest/getCoverArt", methods=["GET", "POST"])
@app.api_route("/rest/getCoverArt.view", methods=["GET", "POST"])
async def get_cover_art(request: Request):
    return await resolve_cover_art(request)

async def resolve_cover_art(request: Request, id_override: Optional[str] = None, hint_type: str = ""):
    id_str = id_override or request.query_params.get("id")
    fallback_image = "https://music.apple.com/assets/favicon/favicon-180.png"
    if not id_str or id_str == "0": return await proxy_image(fallback_image, fallback_image, request)

    if id_str in NAVIDROME_COVER_MAP:
        return await proxy_image(NAVIDROME_COVER_MAP[id_str], fallback_image, request)

    if hint_type == "playlist" or ("-" in id_str and len(id_str) >= 32 and not id_str.startswith(("al-", "apple_pl_", "virtual_mv_"))):
        tracks = await run_in_threadpool(db.get_playlist_tracks, id_str)
        found_cover = False
        if tracks:
            for track in reversed(tracks):
                c_url = str(track.get("coverUrl") or "")
                cid = str(track.get("coverArt", "0"))
                if c_url.startswith("http"):
                    NAVIDROME_COVER_MAP[id_str] = c_url
                    if cid and cid != "0":
                        NAVIDROME_COVER_MAP[cid] = c_url
                    return await proxy_image(c_url, fallback_image, request)
                if cid and cid != "0" and cid != id_str:
                    id_str = cid
                    found_cover = True
                    break
        if not found_cover: return await proxy_image(fallback_image, fallback_image, request)

    is_artist_prefix = id_str.startswith("ar-")
    clean_id = id_str
    if clean_id.startswith("al-") or clean_id.startswith("ar-"):
        clean_id = clean_id[3:]
        
    real_entity_id = clean_id.split("_ctx_")[0] if "_ctx_" in clean_id else clean_id

    if id_str in NAVIDROME_COVER_MAP:
        return await proxy_image(NAVIDROME_COVER_MAP[id_str], fallback_image, request)
    if clean_id in NAVIDROME_COVER_MAP:
        return await proxy_image(NAVIDROME_COVER_MAP[clean_id], fallback_image, request)
    if real_entity_id in NAVIDROME_COVER_MAP:
        return await proxy_image(NAVIDROME_COVER_MAP[real_entity_id], fallback_image, request)

    if get_virtual_artist_meta(real_entity_id):
        pic_url = await get_virtual_artist_cover(real_entity_id)
        if pic_url:
            NAVIDROME_COVER_MAP[id_str] = pic_url
            NAVIDROME_COVER_MAP[real_entity_id] = pic_url
            return await proxy_image(pic_url, fallback_image, request)
        return await proxy_image(fallback_image, fallback_image, request)

    if real_entity_id.startswith("similar-"):
        source_album_id = re.sub(r'\D', '', real_entity_id[len("similar-"):])
        if source_album_id:
            if source_album_id in NAVIDROME_COVER_MAP:
                pic_url = NAVIDROME_COVER_MAP[source_album_id]
                NAVIDROME_COVER_MAP[id_str] = pic_url
                NAVIDROME_COVER_MAP[real_entity_id] = pic_url
                return await proxy_image(pic_url, fallback_image, request)
            try:
                al = await apple_api.get_album_detail(source_album_id)
                pic_url = apple_api.format_artwork(al.get("attributes", {}).get("artwork", {}).get("url", ""))
                if pic_url:
                    NAVIDROME_COVER_MAP[id_str] = pic_url
                    NAVIDROME_COVER_MAP[real_entity_id] = pic_url
                    NAVIDROME_COVER_MAP[source_album_id] = pic_url
                    return await proxy_image(pic_url, fallback_image, request)
            except: pass
        return await proxy_image(fallback_image, fallback_image, request)

    if real_entity_id.startswith("apple_pl_"):
        pl_id = real_entity_id[len("apple_pl_"):]
        try:
            pl_data = await apple_api.get_apple_playlist_detail(pl_id)
            pic_url = apple_api.format_artwork((pl_data.get("attributes") or {}).get("artwork", {}).get("url", ""))
            if pic_url:
                NAVIDROME_COVER_MAP[id_str] = pic_url
                NAVIDROME_COVER_MAP[real_entity_id] = pic_url
                return await proxy_image(pic_url, fallback_image, request)
        except Exception:
            pass
        return await proxy_image(fallback_image, fallback_image, request)

    if real_entity_id.startswith("virtual_mv_room_"):
        room_id = real_entity_id[len("virtual_mv_room_"):]
        try:
            room_item = await apple_api.get_mv_room_videos(room_id)
            pic_url = apple_api.format_artwork((room_item.get("attributes") or {}).get("artwork", {}).get("url", ""))
            if pic_url:
                NAVIDROME_COVER_MAP[id_str] = pic_url
                NAVIDROME_COVER_MAP[real_entity_id] = pic_url
                return await proxy_image(pic_url, fallback_image, request)
        except Exception:
            pass
        return await proxy_image(fallback_image, fallback_image, request)

    if real_entity_id.startswith("virtual_mv_genre_"):
        curator_id = real_entity_id[len("virtual_mv_genre_"):]
        try:
            content = await apple_api.get_genre_content(curator_id)
            pic_url = ""
            for v in (content.get("videos") or []):
                pic_url = apple_api.format_artwork(v.get("attributes", {}).get("artwork", {}).get("url", ""))
                if pic_url:
                    break
            if not pic_url:
                pic_url = content.get("cover") or ""
            if pic_url:
                NAVIDROME_COVER_MAP[id_str] = pic_url
                NAVIDROME_COVER_MAP[real_entity_id] = pic_url
                return await proxy_image(pic_url, fallback_image, request)
        except: pass
        return await proxy_image(fallback_image, fallback_image, request)

    if real_entity_id.startswith("virtual_mv_album_") or real_entity_id.startswith("video_album_"):
        real_id = real_entity_id.replace("virtual_mv_album_", "").replace("video_album_", "")
        try:
            art = await apple_api.get_artist_detail(real_id)
            pic_url = apple_api.format_artwork(art.get("attributes", {}).get("artwork", {}).get("url", ""))
            if pic_url:
                NAVIDROME_COVER_MAP[id_str] = pic_url
                return await proxy_image(pic_url, fallback_image, request)
        except: pass
        return await proxy_image(fallback_image, fallback_image, request)

    if is_video_id(real_entity_id):
        real_mv_id = re.sub(r'\D', '', real_entity_id)
        if real_mv_id:
            try:
                mv = await apple_api.get_music_video_detail(real_mv_id)
                pic_url = apple_api.format_artwork(mv.get("attributes", {}).get("artwork", {}).get("url", ""))
                if pic_url:
                    NAVIDROME_COVER_MAP[id_str] = pic_url
                    NAVIDROME_COVER_MAP[real_entity_id] = pic_url
                    NAVIDROME_COVER_MAP[real_mv_id] = pic_url
                    return await proxy_image(pic_url, fallback_image, request)
            except: pass
        return await proxy_image(fallback_image, fallback_image, request)

    real_id = re.sub(r'\D', '', real_entity_id)
    if real_id and real_id in NAVIDROME_COVER_MAP and not (is_artist_prefix or "artist_" in id_str or "artist_" in real_entity_id):
        pic_url = NAVIDROME_COVER_MAP[real_id]
        NAVIDROME_COVER_MAP[id_str] = pic_url
        return await proxy_image(pic_url, fallback_image, request)

    if real_id:
        try:
            pic_url = ""
            if is_artist_prefix or "artist_" in id_str or "artist_" in real_entity_id:
                art = await apple_api.get_artist_detail(real_id)
                pic_url = art.get("attributes", {}).get("artwork", {}).get("url", "")
            elif hint_type == "album" or id_str.startswith("al-") or "album" in request.url.path:
                al = await apple_api.get_album_detail(real_id)
                pic_url = al.get("attributes", {}).get("artwork", {}).get("url", "")
            else:
                try:
                    song = await apple_api.get_song_detail(real_id)
                    pic_url = song.get("attributes", {}).get("artwork", {}).get("url", "")
                    if not pic_url:
                        albums_rel = song.get("relationships", {}).get("albums", {}).get("data", [])
                        if albums_rel:
                            pic_url = albums_rel[0].get("attributes", {}).get("artwork", {}).get("url", "")
                            if not pic_url and albums_rel[0].get("id"):
                                al = await apple_api.get_album_detail(str(albums_rel[0]["id"]))
                                pic_url = al.get("attributes", {}).get("artwork", {}).get("url", "")
                except Exception:
                    if hint_type != "song":
                        al = await apple_api.get_album_detail(real_id)
                        pic_url = al.get("attributes", {}).get("artwork", {}).get("url", "")

            pic_url = apple_api.format_artwork(pic_url)
            if pic_url:
                NAVIDROME_COVER_MAP[id_str] = pic_url
                NAVIDROME_COVER_MAP[real_entity_id] = pic_url
                if not (is_artist_prefix or "artist_" in id_str or "artist_" in real_entity_id):
                    NAVIDROME_COVER_MAP[real_id] = pic_url
                return await proxy_image(pic_url, fallback_image, request)
        except Exception:
            pass

    return await proxy_image(fallback_image, fallback_image, request)


@app.api_route("/rest/getSong", methods=["GET", "POST"])
@app.api_route("/rest/getSong.view", methods=["GET", "POST"])
async def get_song(request: Request):
    id_str = request.query_params.get("id")
    if not id_str: return build_subsonic_response(error={"code": 10, "message": "Required parameter is missing."})
    
    if is_video_id(id_str):
        real_mv_id = re.sub(r'\D', '', id_str)
        if real_mv_id:
            try:
                mv_data, _ = await asyncio.gather(
                    apple_api.get_music_video_detail(real_mv_id),
                    stream_engine.ensure_video_metrics(real_mv_id),
                    return_exceptions=True
                )
                if isinstance(mv_data, dict) and mv_data.get("attributes"):
                    rels = mv_data.get("relationships", {})
                    mv_artist_id = ""
                    if rels.get("artists", {}).get("data"):
                        mv_artist_id = str(rels["artists"]["data"][0].get("id", ""))
                    album_id = f"virtual_mv_album_{mv_artist_id}" if mv_artist_id else "video_album_0"
                    return build_subsonic_response({"song": map_apple_video(mv_data, album_id=album_id)})
            except: pass
        fallback_metrics = stream_engine.estimate_video_metrics(real_mv_id, {"durationInMillis": 300000})
        display_artist, title_str = "Unknown Artist", f"官方影像_{real_mv_id}"
        return build_subsonic_response({"song": {
            "id": f"vido_{real_mv_id}",         
            "parent": "video_album_0",          
            "albumId": "video_album_0",          
            "isDir": False, "isVideo": True, "hasVideo": True,
            "title": title_str, "name": title_str,                 
            "album": "★ Videos ★", "artist": display_artist,
            "artistId": f"artist_{real_mv_id}",                  
            "albumArtist": display_artist, "albumArtistId": f"artist_{real_mv_id}",
            "coverArt": f"vido_{real_mv_id}", 
            "track": 1, "trackNumber": 1, "discNumber": 1,
            "duration": 300, "year": 2026, "created": "2026-01-01T00:00:00Z",
            "path": f"https://music.apple.com/{apple_api.storefront}/music-video/{real_mv_id}",
            "contentType": "video/mp4", "mimeType": "video/mp4", "suffix": "mp4",
            "type": "video", "mediaType": "Video", "bitRate": fallback_metrics["bitRate"], "size": fallback_metrics["size"]
        }})

    try:
        real_id = re.sub(r'\D', '', id_str)
        if not real_id: return build_subsonic_response(error={"code": 10, "message": "Invalid ID."})
        song_data = await apple_api.get_song_detail(real_id)
        await stream_engine.ensure_audio_metrics(real_id, song_data)
        mapped_song = map_apple_song(song_data, request=request)
        await apple_api.enrich_artists_ids(mapped_song)
        return build_subsonic_response({"song": mapped_song})
    except Exception as e: 
        return build_subsonic_response(error={"code": 0, "message": str(e)})

STREAM_LOG_DEDUPE = LRUCache(maxsize=256)
STREAM_DOWNLOAD_TASKS: Dict[str, asyncio.Task] = {}
MV_LIVE_JOBS: Dict[str, "MVLiveJob"] = {}

class MVLiveJob:
    def __init__(self, cache_key: str, real_id: str, max_bitrate: int, max_height: int, prefer_lowest_bitrate: bool, file_path: str):
        self.cache_key = cache_key
        self.real_id = real_id
        self.max_bitrate = max_bitrate
        self.max_height = max_height
        self.prefer_lowest_bitrate = prefer_lowest_bitrate
        self.file_path = file_path
        self.part_path = f"{file_path}.{os.getpid()}.{int(time.time() * 1000000)}.fmp4.part"
        self.cond = asyncio.Condition()
        self.written_size = 0
        self.written_frags = 0
        self.done = False
        self.error: Optional[Exception] = None
        self.task: Optional[asyncio.Task] = None

    def start(self):
        if self.task is None:
            self.task = asyncio.create_task(self._run())

    async def _run(self):
        try:
            session = await stream_engine.prepare_mv_session(
                self.real_id,
                max_bitrate=self.max_bitrate,
                max_height=self.max_height,
                prefer_lowest_bitrate=self.prefer_lowest_bitrate
            )
            is_mux = session["isMux"]
            v_stream = await asyncio.to_thread(mv_stream.MVStream, session["video"]["rawInit"], session["video"]["trackBase"], b"vide")
            a_stream = (
                await asyncio.to_thread(mv_stream.MVStream, session["audio"]["rawInit"], session["audio"]["trackBase"], b"soun")
                if session.get("audio") else None
            )
            queue = session["queue"]
            total = len(queue)

            f = open(self.part_path, "wb")
            try:
                f.write(session["muxedInit"])
                f.flush()
                async with self.cond:
                    self.written_size = len(session["muxedInit"])
                    self.cond.notify_all()

                concurrency = min(10, max(1, total))
                max_window = max(10, concurrency * 2)
                raw_map: Dict[int, bytes] = {}
                next_fetch = 0
                next_write = 0
                fetch_cond = asyncio.Condition()
                first_err: List[Optional[Exception]] = [None]

                client = stream_engine._get_mv_http_client()
                async def _worker():
                    nonlocal next_fetch
                    while True:
                        async with fetch_cond:
                            while next_fetch < total and (next_fetch - next_write) >= max_window and first_err[0] is None:
                                await fetch_cond.wait()
                            if first_err[0] is not None or next_fetch >= total:
                                return
                            idx = next_fetch
                            next_fetch += 1

                        item = queue[idx]
                        seg = item["seg"]
                        try:
                            raw_bytes = await stream_engine._fetch_range_bytes(client, seg["url"], seg["start"], seg["end"])
                        except Exception as e:
                            async with fetch_cond:
                                if first_err[0] is None:
                                    first_err[0] = e
                                fetch_cond.notify_all()
                            return

                        async with fetch_cond:
                            raw_map[idx] = raw_bytes
                            fetch_cond.notify_all()

                workers = [asyncio.create_task(_worker()) for _ in range(concurrency)]
                sequence = 1
                try:
                    while next_write < total:
                        async with fetch_cond:
                            while next_write not in raw_map and first_err[0] is None:
                                await fetch_cond.wait()
                            if first_err[0] is not None:
                                raise first_err[0]
                            raw_bytes = raw_map.pop(next_write)
                            idx = next_write
                            next_write += 1
                            fetch_cond.notify_all()

                        item = queue[idx]
                        seg = item["seg"]
                        prep = session["video"] if item["track"] == "video" else session["audio"]
                        st_obj = v_stream if item["track"] == "video" else a_stream
                        kid_key = f"{seg['prKey']}|{seg['wvKey']}|{seg['fpKey']}"
                        aes_key = prep["keys"].get(kid_key)

                        clear_frag, n_moof = await asyncio.to_thread(
                            st_obj.fragment,
                            raw_bytes,
                            aes_key,
                            is_mux,
                            sequence,
                            True
                        )
                        sequence += n_moof
                        f.write(clear_frag)
                        f.flush()
                        async with self.cond:
                            self.written_size += len(clear_frag)
                            self.written_frags += 1
                            self.cond.notify_all()
                finally:
                    for w in workers:
                        if not w.done():
                            w.cancel()
                    await asyncio.gather(*workers, return_exceptions=True)
            finally:
                f.close()

            os.replace(self.part_path, self.file_path)
            async with self.cond:
                self.done = True
                self.cond.notify_all()
        except Exception as e:
            if os.path.exists(self.part_path):
                try:
                    os.remove(self.part_path)
                except Exception:
                    pass
            async with self.cond:
                self.error = e
                self.done = True
                self.cond.notify_all()
        finally:
            if MV_LIVE_JOBS.get(self.cache_key) is self:
                MV_LIVE_JOBS.pop(self.cache_key, None)

def _get_or_start_mv_job(real_id: str, max_bitrate: int, max_height: int = 0, prefer_lowest_bitrate: bool = False) -> Tuple[str, str, Optional[MVLiveJob]]:
    tmp_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tmp")
    os.makedirs(tmp_dir, exist_ok=True)
    br_tag = f"_{max_bitrate}" if max_bitrate > 0 else ""
    h_tag = f"_h{max_height}" if max_height > 0 else ""
    l_tag = "_low" if prefer_lowest_bitrate else ""
    cache_key = f"mv_{real_id}{br_tag}{h_tag}{l_tag}"
    file_path = os.path.join(tmp_dir, f"{cache_key}.mp4")

    if os.path.exists(file_path) and os.path.getsize(file_path) > 0:
        return cache_key, file_path, None

    job = MV_LIVE_JOBS.get(cache_key)
    if job is None or (job.done and job.error is not None):
        job = MVLiveJob(cache_key, real_id, max_bitrate, max_height, prefer_lowest_bitrate, file_path)
        MV_LIVE_JOBS[cache_key] = job
        job.start()
    return cache_key, file_path, job

async def handle_apple_mv_stream(request: Request, real_id: str, background_tasks: BackgroundTasks):
    max_br, max_h, prefer_lowest = _parse_hls_limits(request)
    cache_key, file_path, job = _get_or_start_mv_job(real_id, max_br, max_h, prefer_lowest)
    cleanup_time = max(int(APP_CONF.get("stream", {}).get("cleanup_time", 300)), 600)

    async def _delete_mv_later(p_file: str, key: str, delay: int):
        await asyncio.sleep(delay)
        if key in MV_LIVE_JOBS:
            return
        try:
            if os.path.exists(p_file) and (time.time() - os.path.getmtime(p_file)) >= (delay - 1):
                os.remove(p_file)
        except Exception:
            pass

    background_tasks.add_task(_delete_mv_later, file_path, cache_key, cleanup_time)

    if job is not None and request.method == "HEAD":
        await stream_engine.prepare_mv_session(real_id, max_bitrate=max_br, max_height=max_h, prefer_lowest_bitrate=prefer_lowest)
        return Response(
            status_code=200,
            headers={
                "Content-Type": "video/mp4",
                "Accept-Ranges": "bytes",
                "Cache-Control": "no-cache"
            }
        )

    range_header = request.headers.get("Range")
    is_open_from_zero = True
    if range_header:
        r_str = range_header.strip()
        m_open = re.fullmatch(r"bytes=0-", r_str)
        if not m_open:
            is_open_from_zero = False

    if job is not None and is_open_from_zero:
        async with job.cond:
            while job.written_frags < 2 and not job.done:
                await job.cond.wait()
            if job.error is not None and job.written_size == 0:
                raise job.error

        async def _live_fmp4_iterator():
            try:
                f = open(job.part_path, "rb")
            except FileNotFoundError:
                f = open(file_path, "rb")
            pos = 0
            try:
                while True:
                    async with job.cond:
                        while pos >= job.written_size and not job.done:
                            await job.cond.wait()
                        target = job.written_size
                        is_done = job.done
                        err = job.error
                    if pos < target:
                        f.seek(pos)
                        while pos < target:
                            chunk = f.read(min(65536, target - pos))
                            if not chunk:
                                break
                            pos += len(chunk)
                            yield chunk
                    elif is_done:
                        if err is not None:
                            print(f"❌ [MV 实时传输异常] ID={real_id}: {err}")
                        break
            finally:
                f.close()

        return StreamingResponse(
            _live_fmp4_iterator(),
            media_type="video/mp4",
            status_code=200,
            headers={
                "Content-Type": "video/mp4",
                "Cache-Control": "no-cache",
                "Accept-Ranges": "none"
            }
        )

    if job is not None:
        async with job.cond:
            while not job.done:
                await job.cond.wait()
            if job.error is not None:
                raise job.error

    if not os.path.exists(file_path):
        return Response(status_code=503)

    try:
        os.utime(file_path, None)
    except Exception:
        pass

    file_size = os.path.getsize(file_path)
    if file_size <= 0:
        return Response(status_code=503)

    start_byte, end_byte, is_partial, range_ok = _parse_range_header(range_header, file_size)
    if not range_ok:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{file_size}"})

    content_length = end_byte - start_byte + 1
    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-cache",
        "Content-Type": "video/mp4",
        "Content-Length": str(content_length)
    }
    if is_partial:
        headers["Content-Range"] = f"bytes {start_byte}-{end_byte}/{file_size}"

    if request.method == "HEAD":
        return Response(status_code=206 if is_partial else 200, headers=headers)

    def file_iterator():
        with open(file_path, "rb") as f:
            f.seek(start_byte)
            bytes_left = content_length
            while bytes_left > 0:
                chunk = f.read(min(131072, bytes_left))
                if not chunk:
                    break
                yield chunk
                bytes_left -= len(chunk)

    return StreamingResponse(
        file_iterator(),
        media_type="video/mp4",
        status_code=206 if is_partial else 200,
        headers=headers
    )

async def handle_apple_stream(request: Request, real_id: str, background_tasks: BackgroundTasks, is_video: bool = False):
    if is_video:
        return await handle_apple_mv_stream(request, real_id, background_tasks)
    prefer_quality = STREAM_QUALITY
    track_info = await stream_engine.resolve_track(real_id, prefer_quality=prefer_quality, is_video=False)
    codec_tag = track_info.get("codecs", "unknown")

    now_ts = time.time()
    last_log_ts = STREAM_LOG_DEDUPE.get(real_id, 0)
    if int(now_ts - last_log_ts) >= 30:
        STREAM_LOG_DEDUPE[real_id] = now_ts
        print(f"✅ [Wrapper DEBUG] 曲目 ID={real_id} ({codec_tag}) 正在边解边传输...")

    layout = stream_engine.build_audio_layout(track_info)
    if layout is not None:
        entries, total_size = layout
        stream_engine.record_audio_file_size(real_id, prefer_quality, total_size, track_info)
        await stream_engine.ensure_track_keys(track_info, real_id)

        range_header = request.headers.get("Range")
        start_byte, end_byte, is_partial, range_ok = _parse_range_header(range_header, total_size)
        if not range_ok:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{total_size}"})

        content_length = end_byte - start_byte + 1
        headers = {
            "Accept-Ranges": "bytes",
            "Cache-Control": "no-cache",
            "Content-Type": "audio/mp4",
            "Content-Length": str(content_length)
        }
        if is_partial:
            headers["Content-Range"] = f"bytes {start_byte}-{end_byte}/{total_size}"

        if request.method == "HEAD":
            stream_engine.prefetch_audio_segments(track_info, 0, count=6)
            return Response(status_code=206 if is_partial else 200, headers=headers)

        first_idx = 0
        for idx, entry in enumerate(entries):
            if entry["end"] >= start_byte:
                first_idx = idx
                break

        first_entry = entries[first_idx]
        if first_entry["kind"] == "init":
            first_buf = await stream_engine.get_audio_init_bytes(track_info)
            stream_engine.prefetch_audio_segments(track_info, 0, count=6)
        else:
            sidx = first_entry["seg_idx"]
            first_buf = await stream_engine.get_audio_segment_bytes(track_info, sidx)
            stream_engine.prefetch_audio_segments(track_info, sidx + 1, count=6)

        async def audio_stream_iterator():
            for i in range(first_idx, len(entries)):
                entry = entries[i]
                if entry["start"] > end_byte:
                    break
                if i == first_idx:
                    buf = first_buf
                elif entry["kind"] == "init":
                    buf = await stream_engine.get_audio_init_bytes(track_info)
                else:
                    sidx = entry["seg_idx"]
                    stream_engine.prefetch_audio_segments(track_info, sidx + 1, count=6)
                    buf = await stream_engine.get_audio_segment_bytes(track_info, sidx)
                rel_start = max(0, start_byte - entry["start"])
                rel_end = min(len(buf), end_byte - entry["start"] + 1)
                pos = rel_start
                while pos < rel_end:
                    nxt = min(pos + 65536, rel_end)
                    yield buf[pos:nxt]
                    pos = nxt

        return StreamingResponse(
            audio_stream_iterator(),
            media_type="audio/mp4",
            status_code=206 if is_partial else 200,
            headers=headers
        )

    tmp_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tmp")
    os.makedirs(tmp_dir, exist_ok=True)
    ext = "mp4" if is_video else "m4a"
    media_type = "video/mp4" if is_video else "audio/mp4"
    cache_key = f"{'mv_' if is_video else ''}{real_id}_{prefer_quality}"
    file_path = os.path.join(tmp_dir, f"{cache_key}.{ext}")

    async def _download_track():
        valid_segments = track_info["segments"]
        seen_uris = set()
        for seg in valid_segments:
            if seg.get("key") == "track":
                t_uri = seg.get("keyUri") or track_info.get("keyUri")
                if t_uri and t_uri not in seen_uris:
                    seen_uris.add(t_uri)
                    t_iv = seg.get("keyIv") or track_info.get("keyIv")
                    fb_sid = track_info.get("songId") or real_id
                    pair = await asyncio.to_thread(stream_engine.get_aes_key, track_info["adamId"], t_uri, False, t_iv, fb_sid)
                    if pair is None:
                        pair = await asyncio.to_thread(stream_engine.get_aes_key, track_info["adamId"], t_uri, True, t_iv, fb_sid)
                    if pair is None:
                        raise RuntimeError(f"无法获取曲目 {track_info['adamId']} 的 AES 解密密钥 (uri={t_uri})")

        part_path = f"{file_path}.{os.getpid()}.{int(time.time() * 1000000)}.part"
        try:
            client = stream_engine._get_audio_http_client()
            patched_init = await stream_engine.get_patched_init(track_info, client)
            total_dur = float(track_info.get("duration", 0))
            if total_dur > 0:
                patched_init = stream_engine.fix_fmp4_duration(patched_init, total_dur)

            pending_tasks = []
            try:
                with open(part_path, "wb") as f:
                    f.write(patched_init)
                    CONCURRENCY = 5
                    seg_idx = 0

                    async def fetch_and_decrypt(seg_info):
                        return await stream_engine.decrypt_segment(track_info, seg_info, patched_init, client)

                    while seg_idx < len(valid_segments) or pending_tasks:
                        while len(pending_tasks) < CONCURRENCY and seg_idx < len(valid_segments):
                            task = asyncio.create_task(fetch_and_decrypt(valid_segments[seg_idx]))
                            pending_tasks.append(task)
                            seg_idx += 1

                        if pending_tasks:
                            decrypted_seg = await pending_tasks.pop(0)
                            f.write(decrypted_seg)
            finally:
                if pending_tasks:
                    for t in pending_tasks:
                        if not t.done():
                            t.cancel()
                    await asyncio.gather(*pending_tasks, return_exceptions=True)

            os.replace(part_path, file_path)
        except BaseException:
            if os.path.exists(part_path):
                try:
                    os.remove(part_path)
                except Exception:
                    pass
            raise

    if not os.path.exists(file_path):
        dl_task = STREAM_DOWNLOAD_TASKS.get(cache_key)
        if dl_task is None or dl_task.done():
            dl_task = asyncio.create_task(_download_track())
            STREAM_DOWNLOAD_TASKS[cache_key] = dl_task

            def _clear_task(t, k=cache_key):
                if STREAM_DOWNLOAD_TASKS.get(k) is t:
                    STREAM_DOWNLOAD_TASKS.pop(k, None)
                if not t.cancelled():
                    try:
                        t.exception()
                    except Exception:
                        pass

            dl_task.add_done_callback(_clear_task)
        await asyncio.shield(dl_task)

    try:
        os.utime(file_path, None)
    except Exception:
        pass

    cleanup_time = APP_CONF.get("stream", {}).get("cleanup_time", 300)

    async def delete_file_later(p_file: str, key: str, delay: int):
        await asyncio.sleep(delay)
        if key in STREAM_DOWNLOAD_TASKS:
            return
        try:
            if os.path.exists(p_file) and (time.time() - os.path.getmtime(p_file)) >= (delay - 1):
                os.remove(p_file)
        except Exception:
            pass

    background_tasks.add_task(delete_file_later, file_path, cache_key, cleanup_time)

    file_size = os.path.getsize(file_path)
    if file_size <= 0:
        return Response(status_code=503)
    if not is_video:
        stream_engine.record_audio_file_size(real_id, prefer_quality, file_size, track_info)

    range_header = request.headers.get("Range")
    start_byte, end_byte, is_partial, range_ok = _parse_range_header(range_header, file_size)
    if not range_ok:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{file_size}"})

    content_length = end_byte - start_byte + 1

    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-cache",
        "Content-Type": media_type,
        "Content-Length": str(content_length)
    }

    if is_partial:
        headers["Content-Range"] = f"bytes {start_byte}-{end_byte}/{file_size}"

    if request.method == "HEAD":
        return Response(status_code=206 if is_partial else 200, headers=headers)

    def file_iterator():
        with open(file_path, "rb") as f:
            f.seek(start_byte)
            bytes_left = content_length
            while bytes_left > 0:
                chunk = f.read(min(65536, bytes_left))
                if not chunk:
                    break
                yield chunk
                bytes_left -= len(chunk)

    return StreamingResponse(
        file_iterator(),
        media_type=media_type,
        status_code=206 if is_partial else 200,
        headers=headers
    )

@app.api_route("/rest/stream", methods=["GET", "POST", "HEAD"])
@app.api_route("/rest/stream.view", methods=["GET", "POST", "HEAD"])
@app.api_route("/rest/download", methods=["GET", "POST", "HEAD"])
@app.api_route("/rest/download.view", methods=["GET", "POST", "HEAD"])
async def get_stream(request: Request, background_tasks: BackgroundTasks):
    id_str = request.query_params.get("id")
    if not id_str: return Response(status_code=400)
    try:
        id_s = str(id_str)
        is_video = is_video_id(id_s)
        real_id = re.sub(r'\D', '', id_s)
        if not real_id: return Response(status_code=404)
        if is_video and "download" not in request.url.path.lower():
            q_params = dict(request.query_params)
            if is_amcfy_client(request):
                if not q_params.get("maxHeight"):
                    q_params["maxHeight"] = "1080"
                q_params["lowBr"] = "1"
            target_url = f"/rest/hls.m3u8?{urllib.parse.urlencode(q_params)}"
            return RedirectResponse(url=target_url, status_code=303 if request.method == "POST" else 302)
        return await handle_apple_stream(request, real_id, background_tasks, is_video=is_video)
    except Exception as e:
        print(f"❌ [流解析异常] ID={id_str}: {e}")
        return Response(status_code=503)

async def handle_feishin_stream_meta(request: Request, real_id: str, is_video: bool = False):
    if not _verify_feishin_request(request):
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})

    prefer_quality = request.query_params.get("quality") or STREAM_QUALITY
    force_refresh = str(request.query_params.get("refresh", "")).lower() in ("1", "true", "yes")
    meta = await stream_engine.get_stream_metadata(
        real_id,
        prefer_quality=prefer_quality,
        force_refresh=force_refresh,
        is_video=is_video
    )
    print(f"🚀 [Feishin HLS Meta] 曲目 ID={real_id} ({meta.get('codecs', 'unknown')}) 已下发流元数据与密钥，交由客户端流式解密")
    return JSONResponse(content=meta, headers={"Cache-Control": "no-store"})

@app.api_route("/rest/feishinStreamMeta", methods=["GET", "POST"])
@app.api_route("/rest/feishinStreamMeta.view", methods=["GET", "POST"])
async def get_feishin_stream_meta(request: Request):
    id_str = request.query_params.get("id")
    if not id_str: return Response(status_code=400)
    try:
        id_s = str(id_str)
        is_video = is_video_id(id_s)
        real_id = re.sub(r'\D', '', id_s)
        if not real_id: return Response(status_code=404)
        return await handle_feishin_stream_meta(request, real_id, is_video=is_video)
    except Exception as e:
        print(f"❌ [Feishin 流元数据异常] ID={id_str}: {e}")
        return Response(status_code=503)

def _verify_feishin_request(request: Request) -> bool:
    if not os.path.exists("user.txt"):
        return True
    def _clean_auth(val: Optional[str]) -> Optional[str]:
        if not val or str(val).strip().lower() in ("undefined", "null", "none"):
            return None
        return val
    u = _clean_auth(request.query_params.get("u")) or get_current_user(request)
    p = _clean_auth(request.query_params.get("p"))
    t = _clean_auth(request.query_params.get("t"))
    s = _clean_auth(request.query_params.get("s"))
    return verify_user(u, password=p, token=t, salt=s)

async def handle_feishin_mv_meta(request: Request, real_id: str):
    if not _verify_feishin_request(request):
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})
    force_refresh = str(request.query_params.get("refresh", "")).lower() in ("1", "true", "yes")
    meta = await stream_engine.get_mv_metadata(real_id, force_refresh=force_refresh)
    return JSONResponse(content=meta, headers={"Cache-Control": "no-store"})

async def handle_feishin_mv_license(request: Request):
    if not _verify_feishin_request(request):
        return JSONResponse(status_code=401, content={"error": "Unauthorized"})
    body = await request.json()
    adam_id = re.sub(r'\D', '', str(body.get("adamId") or ""))
    uri = str(body.get("uri") or "")
    challenge = str(body.get("challenge") or "")
    if not adam_id or not uri or not challenge:
        return JSONResponse(status_code=400, content={"error": "Missing adamId, uri or challenge"})
    res = await stream_engine.acquire_mv_license(adam_id, uri, challenge)
    return JSONResponse(content=res, headers={"Cache-Control": "no-store"})

@app.api_route("/rest/feishinMvMeta", methods=["GET", "POST"])
@app.api_route("/rest/feishinMvMeta.view", methods=["GET", "POST"])
async def get_feishin_mv_meta(request: Request):
    id_str = request.query_params.get("id")
    if not id_str: return Response(status_code=400)
    try:
        real_id = re.sub(r'\D', '', str(id_str))
        if not real_id: return Response(status_code=404)
        return await handle_feishin_mv_meta(request, real_id)
    except Exception as e:
        print(f"❌ [Feishin MV 元数据异常] ID={id_str}: {e}")
        return Response(status_code=503)

@app.post("/rest/feishinMvLicense")
@app.post("/rest/feishinMvLicense.view")
async def post_feishin_mv_license(request: Request):
    try:
        return await handle_feishin_mv_license(request)
    except Exception as e:
        print(f"❌ [Feishin MV License 异常]: {e}")
        return JSONResponse(status_code=503, content={"error": str(e)})

def process_apple_lyrics(lrc_text: str, separator: str) -> str:
    import re
    if not lrc_text: 
        return ""
    pattern = re.compile(r'^\[(\d{2,}):(\d{2})(?:\.(\d{1,3}))?\](.*)')
    merged_lines = []
    for line in lrc_text.split('\n'):
        match = pattern.match(line)
        if match:
            m, s, ms, val = match.groups()
            time_ms = int(m) * 60000 + int(s) * 1000 + int((ms or "00").ljust(3, '0')[:3])
            text_val = val.strip()
            if merged_lines and merged_lines[-1]["start"] == time_ms:
                prev_val = merged_lines[-1]["value"]
                has_zh_prev = any('\u4e00' <= c <= '\u9fff' for c in prev_val)
                has_zh_curr = any('\u4e00' <= c <= '\u9fff' for c in text_val)
                    
                if has_zh_curr and not has_zh_prev:
                    merged_lines[-1]["value"] = f"{prev_val}{separator}{text_val}"
                elif has_zh_prev and not has_zh_curr:
                    merged_lines[-1]["value"] = f"{text_val}{separator}{prev_val}"
                else:
                    merged_lines[-1]["value"] = f"{prev_val}{separator}{text_val}"
            else:
                merged_lines.append({"start": time_ms, "value": text_val, "tag": f"[{m}:{s}.{ms or '00'}]"})
        else:
            if line.strip():
                merged_lines.append({"start": -1, "value": line.strip(), "tag": ""})
                
    rebuilt_lrc = []
    for item in merged_lines:
        if item["start"] == -1: rebuilt_lrc.append(item["value"])
        else: rebuilt_lrc.append(f"{item['tag']}{item['value']}")
    return '\n'.join(rebuilt_lrc)

@app.api_route("/rest/getLyrics", methods=["GET", "POST"])
@app.api_route("/rest/getLyrics.view", methods=["GET", "POST"])
@app.api_route("/rest/getLyricsBySongId", methods=["GET", "POST"])
@app.api_route("/rest/getLyricsBySongId.view", methods=["GET", "POST"])
async def get_lyrics(request: Request):
    id_str = request.query_params.get("id")
    artist = request.query_params.get("artist", "")
    title = request.query_params.get("title", "")
    client_c = request.query_params.get("c", "")
    fmt = request.query_params.get("f", "")
    code = request.query_params.get("code", "")
    quality = request.query_params.get("quality", "")

    if request.method == "POST":
        try:
            content_type = request.headers.get("content-type", "")
            if "application/json" in content_type:
                body_json = await request.json()
                id_str = id_str or body_json.get("id")
                artist = artist or body_json.get("artist", "")
                title = title or body_json.get("title", "")
                client_c = client_c or body_json.get("c", "")
                fmt = fmt or body_json.get("f", "")
                code = code or body_json.get("code", "")
                quality = quality or body_json.get("quality", "")
            elif "form" in content_type:
                form_data = await request.form()
                id_str = id_str or form_data.get("id")
                artist = artist or form_data.get("artist", "")
                title = title or form_data.get("title", "")
                client_c = client_c or form_data.get("c", "")
                fmt = fmt or form_data.get("f", "")
                code = code or form_data.get("code", "")
                quality = quality or form_data.get("quality", "")
        except Exception:
            pass

    if artist: artist = re.sub(r'\([TQ]\)\s*', '', str(artist))
    if title: title = re.sub(r'\([TQ]\)\s*', '', str(title))

    if not id_str and title:
        try:
            search_res = await apple_api.search(f"{title} {artist}", limit=1)
            songs = search_res.get("songs", [])
            if songs: id_str = str(songs[0]["id"])
        except: pass
                
    if not id_str and not title: 
        return build_subsonic_response(error={"code": 10, "message": "ID is required."}, fmt=fmt)
        
    try:
        real_id = re.sub(r'\D', '', str(id_str or ""))
            
        client_storefront = None
        headers_param = request.query_params.get("headers", "").lower()
        sf_map = {
            'jp': 'jp', 'ja': 'jp', 'tw': 'tw', 'hant': 'tw', 'hk': 'hk', 'mo': 'mo', 'kr': 'kr', 'ko': 'kr',
            'us': 'us', 'gb': 'gb', 'ca': 'ca', 'au': 'au', 'nz': 'nz', 'sg': 'sg', 'my': 'my', 'in': 'in',
            'fr': 'fr', 'de': 'de', 'ch': 'ch', 'at': 'at', 'es': 'es', 'mx': 'mx', 'ar': 'ar', 'cl': 'cl',
            'co': 'co', 'it': 'it', 'ru': 'ru', 'pt': 'pt', 'br': 'br', 'nl': 'nl', 'se': 'se', 'no': 'no',
            'dk': 'dk', 'fi': 'fi', 'pl': 'pl', 'tr': 'tr', 'id': 'id', 'th': 'th', 'vn': 'vn', 'vi': 'vn',
            'sa': 'sa', 'ae': 'ae', 'cn': 'cn', 'hans': 'cn'
        }
        
        for key, val in sf_map.items():
            if key in headers_param:
                client_storefront = val
                break

        if not client_storefront and not apple_api.lyrics_lang:
            accept_lang = request.headers.get("accept-language", "").lower()
            if accept_lang:
                if 'zh-tw' in accept_lang or 'zh-hant' in accept_lang: client_storefront = 'tw'
                elif 'zh-hk' in accept_lang: client_storefront = 'hk'
                elif 'ja' in accept_lang: client_storefront = 'jp'
                elif 'ko' in accept_lang: client_storefront = 'kr'
                else:
                    match = re.search(r'\b[a-z]{2}-([a-z]{2})\b', accept_lang)
                    if match: client_storefront = match.group(1)
        
        code_or_quality = str(code or quality or "").strip()
        is_atmos = (code_or_quality.lower() == "atmos") if code_or_quality else None

        if real_id:
            raw_lrc_text = await apple_api.get_lyrics(real_id, client_storefront, title=title, artist=artist, is_atmos=is_atmos)
        else:
            raw_lrc_text = await apple_api.netease.search_and_get_lyrics(title, artist)
        if not raw_lrc_text: 
            return build_subsonic_response({
                "lyricsList": {"lyrics": [{"id": id_str, "value": ""}]},
                "lyrics": {"artist": artist, "title": title, "value": ""}
            }, fmt=fmt)
            
        is_feishin = False
        ua = str(request.headers.get("user-agent", "")).lower()
        client_c = str(client_c).lower()
        x_nd_client = str(request.headers.get("x-nd-client", "")).lower()
        
        if "feishin" in ua or "feishin" in client_c or "feishin" in x_nd_client:
            is_feishin = True
                
        separator = '_BREAK_' if is_feishin else '\n'
        merged_lrc_text = process_apple_lyrics(raw_lrc_text, separator)

        return build_subsonic_response({
            "lyricsList": {"lyrics": [{"id": id_str, "value": merged_lrc_text}]},
            "lyrics": {"artist": artist, "title": title, "value": merged_lrc_text}
        }, fmt=fmt)
    except Exception as e: 
        return build_subsonic_response(error={"code": 0, "message": str(e)}, fmt=fmt)


@app.api_route("/rest/getArtistInfo", methods=["GET", "POST"])
@app.api_route("/rest/getArtistInfo.view", methods=["GET", "POST"])
@app.api_route("/rest/getArtistInfo2", methods=["GET", "POST"])
@app.api_route("/rest/getArtistInfo2.view", methods=["GET", "POST"])
async def get_artist_info_all(request: Request, id: str = Query(None)):
    try:
        import urllib.parse
        import re

        req_count = request.query_params.get("count")
        if request.method == "POST" and (not id or not req_count):
            try:
                ct = request.headers.get("content-type", "")
                if "application/json" in ct:
                    body = await request.json()
                    if isinstance(body, dict):
                        id = id or body.get("id")
                        req_count = req_count or body.get("count")
                elif "form" in ct:
                    form = await request.form()
                    id = id or form.get("id")
                    req_count = req_count or form.get("count")
            except Exception:
                pass
        if not id:
            return build_subsonic_response(error={"code": 10, "message": "ID is required."})
        id = str(id)

        if id.startswith("similar-"):
            source_album_id = re.sub(r'\D', '', id[len("similar-"):].split("_ctx_")[0])
            pic_url = NAVIDROME_COVER_MAP.get(id) or NAVIDROME_COVER_MAP.get(source_album_id) or ""
            desc = ""
            if source_album_id:
                try:
                    album_data = await apple_api.get_album_detail(source_album_id)
                    attr = album_data.get("attributes", {})
                    fetched_pic = apple_api.format_artwork(attr.get("artwork", {}).get("url", ""))
                    if fetched_pic:
                        pic_url = fetched_pic
                    desc = await apple_api.get_album_description(source_album_id, album_data)
                except Exception:
                    pass
            if pic_url:
                NAVIDROME_COVER_MAP[id] = pic_url
                NAVIDROME_COVER_MAP[f"ar-{id}"] = pic_url
                if source_album_id:
                    NAVIDROME_COVER_MAP[source_album_id] = pic_url
            info_node = {"biography": desc, "musicBrainzId": "", "lastFmUrl": "", "smallImageUrl": pic_url, "mediumImageUrl": pic_url, "largeImageUrl": pic_url, "similarArtist": []}
            return build_subsonic_response({"artistInfo2": info_node} if "getArtistInfo2" in request.url.path else {"artistInfo": info_node})

        v_meta = get_virtual_artist_meta(id)
        if v_meta:
            pic_url = await get_virtual_artist_cover(v_meta["id"])
            if v_meta["type"] == "mv":
                mv_items = await apple_api.get_mv_room_items()
                desc = f"Apple Music 独家音乐会与 MV 播放列表 ({len(mv_items)})"
            else:
                atmos_albums = await apple_api.get_atmos_albums()
                desc = f"Apple Music 杜比全景声专辑 ({len(atmos_albums)})"
            if pic_url:
                NAVIDROME_COVER_MAP[id] = pic_url
                NAVIDROME_COVER_MAP[f"ar-{id}"] = pic_url
            info_node = {"biography": desc, "musicBrainzId": "", "lastFmUrl": "", "smallImageUrl": pic_url, "mediumImageUrl": pic_url, "largeImageUrl": pic_url, "similarArtist": []}
            return build_subsonic_response({"artistInfo2": info_node} if "getArtistInfo2" in request.url.path else {"artistInfo": info_node})
        
        if id.startswith("artist_name_"):
            query_name = id.replace("artist_name_", "")
            while "%" in query_name:
                unquoted = urllib.parse.unquote(query_name)
                if unquoted == query_name: break
                query_name = unquoted
                
            search_res = await apple_api.search(query_name, limit=1, types="artists")
            if search_res.get("artists"):
                real_id = str(search_res["artists"][0]["id"])
                id = f"artist_{real_id}"
            else:
                desc = await apple_api.netease.search_and_get_artist_desc(query_name)
                info_node = {"biography": desc, "smallImageUrl": "", "mediumImageUrl": "", "largeImageUrl": "", "similarArtist": []}
                return build_subsonic_response({"artistInfo2": info_node} if "getArtistInfo2" in request.url.path else {"artistInfo": info_node})

        real_id = re.sub(r'\D', '', id)
        if not real_id or real_id == "0":
            info_node = {"biography": "", "smallImageUrl": "", "mediumImageUrl": "", "largeImageUrl": "", "similarArtist": []}
            return build_subsonic_response({"artistInfo2": info_node} if "getArtistInfo2" in request.url.path else {"artistInfo": info_node})
            
        artist_data = await apple_api.get_artist_detail(real_id)
        if not artist_data: raise Exception("Artist Not Found")
        
        attr = artist_data.get("attributes", {})
        artist_name = attr.get("name", "")
        try:
            count = max(int(req_count if req_count is not None else 20), 1)
        except Exception:
            count = 20

        artwork = attr.get("artwork") or {}
        pic_url = apple_api.format_artwork(artwork.get("url", ""))

        desc, similar_artists = await asyncio.gather(
            apple_api.get_artist_description(real_id, artist_data),
            apple_api.get_similar_artists(real_id, artist_name)
        )
        if not desc:
            desc = "暂无歌手简介"
        similar_artists = similar_artists[:count]
        
        for art in similar_artists:
            if art.get("largeImageUrl"):
                NAVIDROME_COVER_MAP[art["id"]] = art["largeImageUrl"]
        
        info_node = {"biography": desc, "musicBrainzId": "", "lastFmUrl": "", "smallImageUrl": pic_url, "mediumImageUrl": pic_url, "largeImageUrl": pic_url, "similarArtist": similar_artists}
        return build_subsonic_response({"artistInfo2": info_node} if "getArtistInfo2" in request.url.path else {"artistInfo": info_node})
    except Exception as e: 
        return Response(status_code=503, content="Service Unavailable.")

@app.api_route("/rest/getAlbumInfo", methods=["GET", "POST"])
@app.api_route("/rest/getAlbumInfo.view", methods=["GET", "POST"])
@app.api_route("/rest/getAlbumInfo2", methods=["GET", "POST"])
@app.api_route("/rest/getAlbumInfo2.view", methods=["GET", "POST"])
async def get_album_info_all(request: Request, id: str = Query(None)):
    try:
        if request.method == "POST" and not id:
            try:
                ct = request.headers.get("content-type", "")
                if "application/json" in ct:
                    body = await request.json()
                    if isinstance(body, dict):
                        id = body.get("id")
                elif "form" in ct:
                    form = await request.form()
                    id = form.get("id")
            except Exception:
                pass
        if not id:
            return build_subsonic_response(error={"code": 10, "message": "ID is required."})
        id = str(id)
        clean_id = id[3:] if id.startswith("al-") else id
        if clean_id.startswith("apple_pl_"):
            pl_id = clean_id[len("apple_pl_"):]
            pl_data = await apple_api.get_apple_playlist_detail(pl_id)
            attr = pl_data.get("attributes") or {}
            pic_url = apple_api.format_artwork((attr.get("artwork") or {}).get("url", ""))
            notes = attr.get("editorialNotes") or attr.get("description") or {}
            desc = re.sub(r'<[^>]+>', '', str((notes.get("standard") or notes.get("short") or "") if isinstance(notes, dict) else notes)).strip()
            return build_subsonic_response({"albumInfo": {"notes": desc, "musicBrainzId": "", "lastFmUrl": "", "smallImageUrl": pic_url, "mediumImageUrl": pic_url, "largeImageUrl": pic_url}})
        if clean_id.startswith("virtual_mv_room_"):
            room_id = clean_id[len("virtual_mv_room_"):]
            room_item = await apple_api.get_mv_room_videos(room_id)
            attr = room_item.get("attributes") or {}
            pic_url = apple_api.format_artwork((attr.get("artwork") or {}).get("url", ""))
            desc = str((attr.get("editorialNotes") or {}).get("standard") or "")
            return build_subsonic_response({"albumInfo": {"notes": desc, "musicBrainzId": "", "lastFmUrl": "", "smallImageUrl": pic_url, "mediumImageUrl": pic_url, "largeImageUrl": pic_url}})
        real_id = re.sub(r'\D', '', clean_id.split("_ctx_")[0])
        if not real_id or real_id == "0":
            return build_subsonic_response({"albumInfo": {"notes": "", "musicBrainzId": "", "lastFmUrl": "", "smallImageUrl": "", "mediumImageUrl": "", "largeImageUrl": ""}})

        album_data = await apple_api.get_album_detail(real_id)
        attr = album_data.get("attributes", {})
        pic_url = apple_api.format_artwork(attr.get("artwork", {}).get("url", ""))
        desc = await apple_api.get_album_description(real_id, album_data)

        info_node = {
            "notes": desc,
            "musicBrainzId": "",
            "lastFmUrl": "",
            "smallImageUrl": pic_url,
            "mediumImageUrl": pic_url,
            "largeImageUrl": pic_url
        }
        return build_subsonic_response({"albumInfo": info_node})
    except Exception as e:
        return build_subsonic_response({"albumInfo": {"notes": "", "musicBrainzId": "", "lastFmUrl": "", "smallImageUrl": "", "mediumImageUrl": "", "largeImageUrl": ""}})

@app.api_route("/rest/search2", methods=["GET", "POST"])
@app.api_route("/rest/search2.view", methods=["GET", "POST"])
@app.api_route("/rest/search3", methods=["GET", "POST"])
@app.api_route("/rest/search3.view", methods=["GET", "POST"])
async def search3(request: Request):
    query = request.query_params.get("query", "")
    song_count = min(int(request.query_params.get("songCount", 20)), 251)
    
    search_result = {"song": [], "album": [], "artist": []}
    if not query or not query.strip():
        return build_subsonic_response({"searchResult3": search_result, "searchResult2": search_result})

    try:
        data = await apple_api.search(query, limit=song_count)

        if data["songs"]:
            search_result["song"] = [map_apple_song(s, request=request) for s in data["songs"]]

        if data["albums"]:
            for al in data["albums"]:
                attr = al.get("attributes", {})
                al_id = str(al["id"])
                pic_url = apple_api.format_artwork(attr.get("artwork", {}).get("url", ""))
                NAVIDROME_COVER_MAP[al_id] = pic_url
                
                rels = al.get("relationships", {})
                artist_name = attr.get("artistName", "Unknown")
                parsed_artists = apple_api.parse_artists(
                    artist_name,
                    rels.get("artists", {}).get("data", []),
                    artist_url=attr.get("artistUrl", "")
                )
                formatted_artist_id = parsed_artists[0]["id"] if parsed_artists else "0"
                
                album_name = attr.get("name", "Unknown")
                track_count = attr.get("trackCount", 1)
                is_single = attr.get("isSingle", False)
                
                release_type = "album"
                if " - EP" in album_name or album_name.endswith(" EP"):
                    release_type = "ep"
                elif " - Single" in album_name or album_name.endswith(" Single") or is_single:
                    if track_count >= 2:
                        release_type = "ep"
                    else:
                        release_type = "single"
                        
                release_date = attr.get("releaseDate", "2024-01-01")
                year_val = 2024
                try: year_val = int(str(release_date)[:4])
                except: pass

                search_result["album"].append({
                    "id": al_id, "name": album_name,
                    "artist": artist_name, "artistId": formatted_artist_id,
                    "displayArtist": artist_name,
                    "artists": [dict(a) for a in parsed_artists],
                    "albumArtists": [dict(a) for a in parsed_artists],
                    "coverArt": al_id, "songCount": track_count,
                    "duration": 0, "created": f"{release_date}T00:00:00.000Z",
                    "year": year_val,
                    "releaseType": release_type
                })

        matched_virtual = build_subsonic_virtual_artists(query)
        if matched_virtual:
            search_result["artist"].extend(matched_virtual)

        if data["artists"]:
            for ar in data["artists"]:
                attr = ar.get("attributes", {})
                ar_id = str(ar["id"])
                pic_url = apple_api.format_artwork(attr.get("artwork", {}).get("url", ""))
                if pic_url:
                    NAVIDROME_COVER_MAP[ar_id] = pic_url
                    NAVIDROME_COVER_MAP[f"artist_{ar_id}"] = pic_url
                    
                search_result["artist"].append({
                    "id": ar_id, "name": attr.get("name", "Unknown"),
                    "coverArt": f"artist_{ar_id}", "artistImageUrl": pic_url,  
                    "albumCount": 1 
                })

        await apple_api.enrich_artists_ids(search_result["song"], wait_timeout=0.0)
        await apple_api.enrich_artists_ids(search_result["album"], wait_timeout=0.0)
        return build_subsonic_response({"searchResult3": search_result, "searchResult2": search_result})
        
    except Exception as e: 
        return build_subsonic_response(error={"code": 0, "message": str(e)})

@app.api_route("/rest/getAlbum", methods=["GET", "POST"])
@app.api_route("/rest/getAlbum.view", methods=["GET", "POST"])
@app.api_route("/rest/getMusicDirectory", methods=["GET", "POST"])
@app.api_route("/rest/getMusicDirectory.view", methods=["GET", "POST"])
async def get_album_and_dir(request: Request):
    id_str = request.query_params.get("id")
    if not id_str: return build_subsonic_response(error={"code": 10, "message": "ID is required."})

    if id_str == "videos":
        current_user = get_current_user(request)
        videos_raw = await apple_api.get_featured_music_videos(limit=100)
        songs = [
            format_subsonic_video_item(v, album_id="videos", track_num=idx + 1, current_user=current_user)
            for idx, v in enumerate(videos_raw)
        ]
        if "getMusicDirectory" in request.url.path:
            return build_subsonic_response({"directory": {"id": "videos", "parent": "1", "name": "★ Videos ★", "child": songs}})
        album_node = {
            "id": "videos", "name": "★ Videos ★", "artist": "Apple Music",
            "artistId": "0", "songCount": len(songs),
            "duration": sum(s.get("duration", 0) for s in songs),
            "coverArt": songs[0]["coverArt"] if songs else "videos", "song": songs
        }
        return build_subsonic_response({"album": album_node})

    if is_video_id(id_str):
        current_user = get_current_user(request)
        real_mv_id = re.sub(r'\D', '', id_str)
        if real_mv_id:
            mv_data = await apple_api.get_music_video_detail(real_mv_id)
            if isinstance(mv_data, dict) and mv_data.get("attributes"):
                vid_item = format_subsonic_video_item(mv_data, album_id=id_str, track_num=1, current_user=current_user)
                if "getMusicDirectory" in request.url.path:
                    return build_subsonic_response({"directory": {"id": id_str, "parent": "videos", "name": vid_item["title"], "child": [vid_item]}})
                album_node = {
                    "id": id_str, "name": vid_item["title"], "artist": vid_item["artist"],
                    "artistId": vid_item["artistId"], "songCount": 1,
                    "duration": vid_item["duration"], "coverArt": vid_item["coverArt"], "song": [vid_item]
                }
                return build_subsonic_response({"album": album_node})

    if id_str.startswith("virtual_mv_album_") or id_str.startswith("video_album_"):
        real_artist_id = id_str.replace("virtual_mv_album_", "").replace("video_album_", "")
        display_artist = "Artist"
        try:
            art = await apple_api.get_artist_detail(real_artist_id)
            display_artist = art.get("attributes", {}).get("name", "Artist")
            pic_url = apple_api.format_artwork(art.get("attributes", {}).get("artwork", {}).get("url", ""))
            if pic_url: NAVIDROME_COVER_MAP[id_str] = pic_url
        except: pass
        videos_raw = await apple_api.get_artist_music_videos(real_artist_id)
        songs = [
            map_apple_video(v, album_id=id_str, force_artist_name=display_artist, force_artist_id=f"artist_{real_artist_id}", track_num=idx + 1)
            for idx, v in enumerate(videos_raw)
        ]
        if "getMusicDirectory" in request.url.path:
            return build_subsonic_response({"directory": {"id": id_str, "parent": "1", "name": "★ Videos ★", "child": songs}})
        album_node = {
            "id": id_str, "name": "★ Videos ★", "artist": display_artist,
            "artistId": f"artist_{real_artist_id}", "songCount": len(songs),
            "duration": sum(s.get("duration", 0) for s in songs),
            "coverArt": id_str, "song": songs
        }
        return build_subsonic_response({"album": album_node})

    if id_str.startswith("apple_pl_"):
        pl_id = id_str[len("apple_pl_"):]
        pl_data = await apple_api.get_apple_playlist_detail(pl_id)
        attr = pl_data.get("attributes") or {}
        pl_name = str(attr.get("name") or pl_id)
        curator = str(attr.get("curatorName") or "Apple Music")
        pic_url = apple_api.format_artwork((attr.get("artwork") or {}).get("url", ""))
        if pic_url:
            NAVIDROME_COVER_MAP[id_str] = pic_url
        tracks_raw = pl_data.get("tracks") or []
        songs = []
        for idx, t in enumerate(tracks_raw):
            if not isinstance(t, dict) or not t.get("attributes"):
                continue
            if t.get("type") == "music-videos":
                item = map_apple_video(t, album_id=id_str, track_num=idx + 1)
                item["album"] = pl_name
                songs.append(item)
            else:
                item = map_apple_song(t, request=request)
                item["parent"] = id_str
                item["albumId"] = id_str
                item["track"] = idx + 1
                songs.append(item)
        if "getMusicDirectory" in request.url.path:
            return build_subsonic_response({"directory": {"id": id_str, "parent": "1", "name": pl_name, "child": songs}})
        notes = attr.get("editorialNotes") or attr.get("description") or {}
        desc = re.sub(r'<[^>]+>', '', str((notes.get("standard") or notes.get("short") or "") if isinstance(notes, dict) else notes)).strip()
        album_node = {
            "id": id_str, "name": pl_name, "artist": curator,
            "artistId": "virtual_artist_mv", "songCount": len(songs),
            "duration": sum(s.get("duration", 0) for s in songs),
            "coverArt": id_str, "comment": desc, "song": songs, "releaseType": "album"
        }
        return build_subsonic_response({"album": album_node})

    if id_str.startswith("virtual_mv_room_"):
        room_id = id_str[len("virtual_mv_room_"):]
        room_item = await apple_api.get_mv_room_videos(room_id)
        attr = room_item.get("attributes") or {}
        room_name = str(attr.get("name") or "★ Videos ★")
        pic_url = apple_api.format_artwork((attr.get("artwork") or {}).get("url", ""))
        if pic_url:
            NAVIDROME_COVER_MAP[id_str] = pic_url
        videos_raw = room_item.get("videos") or []
        songs = [
            map_apple_video(v, album_id=id_str, track_num=idx + 1)
            for idx, v in enumerate(videos_raw)
        ]
        for s in songs:
            s["album"] = room_name
        if "getMusicDirectory" in request.url.path:
            return build_subsonic_response({"directory": {"id": id_str, "parent": "1", "name": room_name, "child": songs}})
        album_node = {
            "id": id_str, "name": room_name, "artist": "MV视频",
            "artistId": "virtual_artist_mv", "songCount": len(songs),
            "duration": sum(s.get("duration", 0) for s in songs),
            "coverArt": id_str, "song": songs
        }
        return build_subsonic_response({"album": album_node})

    if id_str.startswith("virtual_mv_genre_"):
        curator_id = id_str[len("virtual_mv_genre_"):]
        content = await apple_api.get_genre_content(curator_id)
        videos_raw = content.get("videos") or []
        genre_name = content.get("name") or "Apple Music"
        songs = [
            map_apple_video(v, album_id=id_str, track_num=idx + 1)
            for idx, v in enumerate(videos_raw)
        ]
        if "getMusicDirectory" in request.url.path:
            return build_subsonic_response({"directory": {"id": id_str, "parent": "1", "name": "★ Videos ★", "child": songs}})
        album_node = {
            "id": id_str, "name": "★ Videos ★", "artist": genre_name,
            "artistId": "0", "songCount": len(songs),
            "duration": sum(s.get("duration", 0) for s in songs),
            "coverArt": id_str, "song": songs
        }
        return build_subsonic_response({"album": album_node})
    
    try:
        real_id = re.sub(r'\D', '', id_str)
        if not real_id: return build_subsonic_response(error={"code": 10, "message": "Invalid ID."})
        
        album_data = await apple_api.get_album_detail(real_id)
        attr = album_data.get("attributes", {})
        rels = album_data.get("relationships", {})
        tracks_data = rels.get("tracks", {}).get("data", [])

        artist_name = attr.get("artistName", "Unknown")
        parsed_artists = apple_api.parse_artists(
            artist_name,
            rels.get("artists", {}).get("data", []),
            artist_url=attr.get("artistUrl", "")
        )
        formatted_artist_id = parsed_artists[0]["id"] if parsed_artists else "0"

        songs = [
            map_apple_song(s, request=request, album_artists=parsed_artists, album_artist_name=artist_name)
            for s in tracks_data
        ]

        album_name = attr.get("name", "Unknown")
        track_count = attr.get("trackCount", len(songs))
        is_single = attr.get("isSingle", False)

        release_type = "album"
        if " - EP" in album_name or album_name.endswith(" EP"):
            release_type = "ep"
        elif " - Single" in album_name or album_name.endswith(" Single") or is_single:
            if track_count >= 2:
                release_type = "ep"
            else:
                release_type = "single"

        if "getMusicDirectory" in request.url.path:
            await apple_api.enrich_artists_ids(songs)
            return build_subsonic_response({"directory": {"id": id_str, "parent": "1", "name": album_name, "child": songs}})

        album_desc = await apple_api.get_album_description(real_id, album_data)
        album_node = {
            "id": id_str, "name": album_name,
            "artist": artist_name, "artistId": formatted_artist_id,
            "displayArtist": artist_name,
            "artists": [dict(a) for a in parsed_artists],
            "albumArtists": [dict(a) for a in parsed_artists],
            "songCount": len(songs), "coverArt": id_str,
            "comment": album_desc, "song": songs, "releaseType": release_type
        }
        await apple_api.enrich_artists_ids(album_node)
        return build_subsonic_response({"album": album_node})
    except Exception as e: 
        return Response(status_code=503)

@app.api_route("/rest/getArtist", methods=["GET", "POST"])
@app.api_route("/rest/getArtist.view", methods=["GET", "POST"])
async def get_artist(request: Request):
    id_str = request.query_params.get("id")
    if not id_str: return build_subsonic_response(error={"code": 10, "message": "ID is required."})
    if id_str.startswith("similar-"):
        source_album_id = re.sub(r'\D', '', id_str[len("similar-"):].split("_ctx_")[0])
        album_name = ""
        if source_album_id:
            try:
                src_album = await apple_api.get_album_detail(source_album_id)
                src_attr = src_album.get("attributes", {})
                album_name = src_attr.get("name", "")
                src_pic = apple_api.format_artwork(src_attr.get("artwork", {}).get("url", "")) or NAVIDROME_COVER_MAP.get(source_album_id, "")
                if src_pic:
                    NAVIDROME_COVER_MAP[id_str] = src_pic
                    NAVIDROME_COVER_MAP[f"ar-{id_str}"] = src_pic
                    NAVIDROME_COVER_MAP[source_album_id] = src_pic
            except Exception:
                pass
        similar_albums_raw = await apple_api.get_similar_albums(source_album_id) if source_album_id else []
        subsonic_albums = []
        for al in similar_albums_raw:
            attr = al.get("attributes", {})
            al_id = str(al.get("id", ""))
            pic_url = apple_api.format_artwork(attr.get("artwork", {}).get("url", ""))
            if pic_url:
                NAVIDROME_COVER_MAP[al_id] = pic_url
            rels = al.get("relationships", {})
            al_artist_name = attr.get("artistName", "Unknown")
            parsed_artists = apple_api.parse_artists(
                al_artist_name,
                rels.get("artists", {}).get("data", []),
                artist_url=attr.get("artistUrl", "")
            )
            formatted_artist_id = parsed_artists[0]["id"] if parsed_artists else "0"
            al_name = attr.get("name", "Unknown")
            track_count = attr.get("trackCount", 1)
            is_single = attr.get("isSingle", False)
            release_type = "album"
            if " - EP" in al_name or al_name.endswith(" EP"):
                release_type = "ep"
            elif " - Single" in al_name or al_name.endswith(" Single") or is_single:
                release_type = "ep" if track_count >= 2 else "single"
            release_date = attr.get("releaseDate", "2024-01-01")
            year_val = 2024
            try:
                year_val = int(str(release_date)[:4])
            except: pass
            subsonic_albums.append({
                "id": al_id, "name": al_name,
                "artist": al_artist_name, "artistId": formatted_artist_id,
                "displayArtist": al_artist_name,
                "artists": [dict(a) for a in parsed_artists],
                "albumArtists": [dict(a) for a in parsed_artists],
                "coverArt": al_id, "songCount": track_count,
                "created": f"{release_date}T00:00:00.000Z",
                "year": year_val,
                "releaseDate": release_date,
                "releaseType": release_type
            })
        await apple_api.enrich_artists_ids(subsonic_albums, wait_timeout=0.0)
        display_name = f"相似专辑 - {album_name}" if album_name else "相似专辑"
        return build_subsonic_response({
            "artist": {
                "id": id_str, "name": display_name,
                "albumCount": len(subsonic_albums), "coverArt": id_str,
                "album": subsonic_albums
            }
        })

    v_meta = get_virtual_artist_meta(id_str)
    if v_meta:
        subsonic_albums = []
        raw_items = await (apple_api.get_mv_room_items() if v_meta["type"] == "mv" else apple_api.get_atmos_albums())
        for al in raw_items:
            attr = al.get("attributes", {})
            al_id = str(al.get("id", ""))
            pic_url = apple_api.format_artwork((attr.get("artwork") or {}).get("url", ""))
            if pic_url:
                NAVIDROME_COVER_MAP[al_id] = pic_url
            al_artist_name = attr.get("artistName", v_meta["name"])
            if v_meta["type"] == "mv" and al.get("type") in ("mv_playlist", "mv_room_videos"):
                formatted_artist_id = v_meta["id"]
                parsed_artists = [{"id": v_meta["id"], "name": al_artist_name}]
            else:
                rels = al.get("relationships", {})
                parsed_artists = apple_api.parse_artists(
                    al_artist_name,
                    rels.get("artists", {}).get("data", []),
                    artist_url=attr.get("artistUrl", "")
                )
                formatted_artist_id = parsed_artists[0]["id"] if parsed_artists and parsed_artists[0]["id"] != "0" else v_meta["id"]
            al_name = attr.get("name", "Unknown")
            track_count = attr.get("trackCount", 1)
            is_single = attr.get("isSingle", False)
            release_type = "album"
            if " - EP" in al_name or al_name.endswith(" EP"):
                release_type = "ep"
            elif " - Single" in al_name or al_name.endswith(" Single") or is_single:
                release_type = "ep" if track_count >= 2 else "single"
            release_date = str(attr.get("releaseDate") or "2024-01-01")[:10]
            year_val = 2024
            try:
                year_val = int(release_date[:4])
            except: pass
            subsonic_albums.append({
                "id": al_id, "name": al_name,
                "artist": al_artist_name, "artistId": formatted_artist_id,
                "displayArtist": al_artist_name,
                "artists": [dict(a) for a in parsed_artists],
                "albumArtists": [dict(a) for a in parsed_artists],
                "coverArt": al_id, "songCount": track_count,
                "created": f"{release_date}T00:00:00.000Z",
                "year": year_val,
                "releaseDate": release_date,
                "releaseType": release_type
            })
        await apple_api.enrich_artists_ids(subsonic_albums, wait_timeout=0.0)
        await get_virtual_artist_cover(v_meta["id"])
        return build_subsonic_response({
            "artist": {
                "id": id_str, "name": v_meta["name"],
                "albumCount": len(subsonic_albums), "coverArt": id_str,
                "album": subsonic_albums
            }
        })
    
    original_requested_id = id_str
    
    if id_str.startswith("artist_name_"):
        query_name = id_str.replace("artist_name_", "")
        while "%" in query_name:
            unquoted = urllib.parse.unquote(query_name)
            if unquoted == query_name: break
            query_name = unquoted
            
        search_res = await apple_api.search(query_name, limit=1, types="artists")
        if search_res.get("artists"):
            real_id = str(search_res["artists"][0]["id"])
            id_str = f"artist_{real_id}"
        else:
            return build_subsonic_response({"artist": {"id": original_requested_id, "name": query_name, "albumCount": 0, "album": []}})

    real_id = re.sub(r'\D', '', id_str)
    artist_cache_key = original_requested_id
    
    try:
        subsonic_albums = []
        artist_data, all_valid_albums_raw, artist_videos = await asyncio.gather(
            apple_api.get_artist_detail(real_id),
            apple_api.get_artist_albums(real_id, limit=100),
            apple_api.get_artist_music_videos(real_id)
        )
        artist_name = artist_data.get("attributes", {}).get("name", "Artist")

        if artist_videos:
            virtual_mv_album_id = f"video_album_{real_id}"
            subsonic_albums.append({
                "id": virtual_mv_album_id, "name": "★ Videos ★", "artist": artist_name,
                "artistId": artist_cache_key, "coverArt": artist_cache_key,
                "songCount": len(artist_videos), "duration": sum(int(v.get("attributes", {}).get("durationInMillis", 0)) // 1000 for v in artist_videos),
                "year": 2099, "created": "2099-01-01T00:00:00.000Z"
            })
        
        for al in all_valid_albums_raw:
            attr = al.get("attributes", {})
            
            al_id = str(al["id"])
            pic_url = apple_api.format_artwork(attr.get("artwork", {}).get("url", ""))
            NAVIDROME_COVER_MAP[al_id] = pic_url
            
            album_name = attr.get("name", "Unknown")
            track_count = attr.get("trackCount", 1)
            is_single = attr.get("isSingle", False)
            
            release_type = "album"
            if " - EP" in album_name or album_name.endswith(" EP"):
                release_type = "ep"
            elif " - Single" in album_name or album_name.endswith(" Single") or is_single:
                if track_count >= 2:
                    release_type = "ep"
                else:
                    release_type = "single"
                    
            release_date = attr.get("releaseDate", "2024-01-01")
            year_val = 2024
            try:
                year_val = int(str(release_date)[:4])
            except: pass

            al_artist_name = attr.get("artistName") or artist_name
            parsed_artists = apple_api.parse_artists(
                al_artist_name,
                al.get("relationships", {}).get("artists", {}).get("data", []),
                fallback_artist_id=artist_cache_key,
                artist_url=attr.get("artistUrl", "")
            )
            al_formatted_artist_id = parsed_artists[0]["id"] if parsed_artists else artist_cache_key

            subsonic_albums.append({
                "id": al_id, "name": album_name,
                "artist": al_artist_name, "artistId": al_formatted_artist_id,
                "displayArtist": al_artist_name,
                "artists": [dict(a) for a in parsed_artists],
                "albumArtists": [dict(a) for a in parsed_artists],
                "coverArt": al_id, "songCount": track_count,
                "created": f"{release_date}T00:00:00.000Z",
                "year": year_val,
                "releaseDate": release_date,
                "releaseType": release_type
            })

        await apple_api.enrich_artists_ids(subsonic_albums, wait_timeout=0.0)
        return build_subsonic_response({
            "artist": {
                "id": artist_cache_key, "name": artist_name, 
                "albumCount": len(subsonic_albums), "coverArt": artist_cache_key, 
                "album": subsonic_albums
            }
        })
    except Exception as e: 
        return Response(status_code=503, content="Service Unavailable.")

def refresh_playlist_track_metrics(track_obj: dict) -> dict:
    song_id = str(track_obj.get("id", ""))
    dur_sec = int(track_obj.get("duration") or 0)
    dur_ms = dur_sec * 1000
    is_vid = (
        is_video_id(song_id)
        or bool(track_obj.get("isVideo"))
        or bool(track_obj.get("hasVideo"))
    )
    if is_vid:
        real_mv_id = re.sub(r'\D', '', song_id)
        vm = stream_engine.estimate_video_metrics(real_mv_id, {"durationInMillis": dur_ms})
        track_obj["size"] = vm["size"]
        track_obj["bitRate"] = vm["bitRate"]
        track_obj["bit_rate"] = vm["bitRate"]
    else:
        real_sid = re.sub(r'\D', '', song_id)
        traits = ["lossless"]
        if track_obj.get("isHiRes") or track_obj.get("hires"):
            traits.append("hi-res-lossless")
        is_atmos = str(track_obj.get("codec") or "").lower() == "atmos"
        am = stream_engine.estimate_audio_metrics(
            real_sid,
            {"durationInMillis": dur_ms, "audioTraits": traits},
            force_atmos=is_atmos
        )
        track_obj["size"] = am["size"]
        track_obj["bitRate"] = am["bitRate"]
        track_obj["bit_rate"] = am["bitRate"]
        track_obj["sampleRate"] = am["sampleRate"]
        track_obj["sample_rate"] = am["sampleRate"]
        track_obj["samplingRate"] = am["sampleRate"]
        track_obj["bitDepth"] = am["bitDepth"]
        track_obj["bit_depth"] = am["bitDepth"]
        track_obj["channels"] = am["channels"]
        track_obj["channelCount"] = am["channels"]
    return track_obj

def format_subsonic_playlist(pl: dict, current_user: str):
    tracks = db.get_playlist_tracks(pl["id"])
    cover_id = str(pl["id"]) 
    total_size = 0
    if tracks:
        for track in tracks:
            total_size += refresh_playlist_track_metrics(dict(track)).get("size", 0)
        for track in reversed(tracks):
            cid = str(track.get("coverArt", "0"))
            if cid and cid != "0":
                cover_id = cid
                break
    real_owner = pl.get("owner") or current_user 
    return {
        "id": str(pl["id"]), "name": str(pl.get("name", "")), "owner": real_owner,
        "public": False, "songCount": int(pl.get("song_count", 0)), "duration": int(pl.get("duration", 0)),
        "size": total_size,
        "created": time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime(pl.get("created", time.time()))),
        "changed": time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime(pl.get("updated", time.time()))),
        "coverArt": cover_id, "allowedUser": True, "isOwner": True      
    }

@app.api_route("/rest/getPlaylist", methods=["GET", "POST"])
@app.api_route("/rest/getPlaylist.view", methods=["GET", "POST"])
async def sub_get_playlist(request: Request, id: str = Query(...)):
    current_user = get_current_user(request) 
    pl = await run_in_threadpool(db.get_playlist, id, current_user)
    if not pl: return build_subsonic_response(error={"code": 70, "message": "Playlist not found"})

    tracks = await run_in_threadpool(db.get_playlist_tracks, id)
    cover_id = str(id)
    if tracks:
        for track in reversed(tracks):
            cid = str(track.get("coverArt", "0"))
            if cid and cid != "0":
                cover_id = cid
                break

    is_feishin = False
    ua = str(request.headers.get("user-agent", "")).lower()
    client_c = str(request.query_params.get("c", "")).lower()
    if "feishin" in ua or "feishin" in client_c:
        is_feishin = True

    formatted_tracks = []
    total_size = 0
    for t in tracks:
        track_obj = refresh_playlist_track_metrics(dict(t))
        total_size += track_obj.get("size", 0)
        song_id = str(track_obj.get("id", ""))
        if is_video_id(song_id):
            real_mv_id = re.sub(r'\D', '', song_id)
            cur_path = str(track_obj.get("path") or "")
            if "/music-video/" not in cur_path:
                track_obj["path"] = f"https://music.apple.com/{apple_api.storefront}/music-video/{real_mv_id}"
            if not track_obj.get("album"):
                track_obj["album"] = "★ Videos ★"
            track_obj["isVideo"] = True
            track_obj["hasVideo"] = True
            track_obj["contentType"] = "video/mp4"
            track_obj["mimeType"] = "video/mp4"
            track_obj["suffix"] = "mp4"
            track_obj["type"] = "Video"
            track_obj["mediaType"] = "Video"
        
        if is_feishin:
            if "trackNumber" in track_obj and "track" not in track_obj:
                track_obj["track"] = track_obj["trackNumber"]
            if "id" in track_obj: 
                track_obj["id"] = str(track_obj["id"])
            formatted_tracks.append(track_obj)
        else:
            safe_track = {}
            allowed_keys = [
                "id", "parent", "isDir", "title", "album", "artist", "track",
                "year", "genre", "coverArt", "size", "contentType", "suffix",
                "duration", "bitRate", "samplingRate", "bitDepth", "channelCount",
                "path", "playCount", "discNumber",
                "created", "albumId", "artistId", "type", "isVideo", "hasVideo", "mediaType"
            ]
            for k in allowed_keys:
                if k in track_obj and not isinstance(track_obj[k], (dict, list)):
                    safe_track[k] = track_obj[k]
                    
            safe_track["id"] = str(track_obj.get("id", "0"))
            safe_track["title"] = str(track_obj.get("title") or track_obj.get("name") or "Unknown Title")
            safe_track["track"] = int(track_obj.get("trackNumber") or track_obj.get("track") or 1)
            safe_track["duration"] = int(track_obj.get("duration") or 300)
            safe_track["isDir"] = False

            formatted_tracks.append(safe_track)

    real_owner = pl.get("owner") or current_user
    pl_data = {
        "id": str(pl["id"]), "name": str(pl.get("name", "")), "owner": real_owner, "public": False,
        "songCount": int(pl.get("song_count", 0)), "duration": int(pl.get("duration", 0)),
        "size": total_size,
        "created": time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime(pl.get("created", time.time()))),
        "coverArt": cover_id, "allowedUser": True, "isOwner": True, "entry": formatted_tracks
    }
    return build_subsonic_response({"playlist": pl_data})

@app.api_route("/rest/getPlaylists", methods=["GET", "POST"])
@app.api_route("/rest/getPlaylists.view", methods=["GET", "POST"])
async def sub_get_playlists(request: Request):
    current_user = get_current_user(request) 
    pls = db.get_playlists(current_user)
    formatted_pls = [format_subsonic_playlist(p, current_user) for p in pls]
    return build_subsonic_response({"playlists": {"playlist": formatted_pls}})

async def _resolve_subsonic_playlist_items(raw_ids: list, request: Request) -> list:
    raw_sids = [str(sid) for sid in raw_ids if re.sub(r'\D', '', str(sid))]
    if not raw_sids:
        return []

    async def _one(raw_sid: str):
        try:
            real_sid = re.sub(r'\D', '', raw_sid)
            if not real_sid:
                return None
            if is_video_id(raw_sid):
                mv_data = await apple_api.get_music_video_detail(real_sid)
                if mv_data and mv_data.get("attributes"):
                    rels = mv_data.get("relationships", {})
                    mv_artist_id = str(rels["artists"]["data"][0].get("id", "")) if rels.get("artists", {}).get("data") else ""
                    mv_album_id = f"virtual_mv_album_{mv_artist_id}" if mv_artist_id else "video_album_0"
                    video_obj = map_apple_video(mv_data, album_id=mv_album_id)
                    video_obj["id"] = raw_sid
                    return video_obj
                return None
            s_data = await apple_api.get_song_detail(real_sid)
            if s_data and s_data.get("attributes"):
                return map_apple_song(s_data, request=request)
        except Exception:
            return None
        return None

    results = await asyncio.gather(*(_one(sid) for sid in raw_sids))
    return [r for r in results if r]

@app.api_route("/rest/updatePlaylist", methods=["GET", "POST"])
@app.api_route("/rest/updatePlaylist.view", methods=["GET", "POST"])
async def sub_update_playlist(request: Request, playlistId: str = Query(...)):
    name = request.query_params.get("name")
    song_ids_to_add = request.query_params.getlist("songIdToAdd")
    song_indexes_to_remove = request.query_params.getlist("songIndexToRemove")

    if name:
        db.update_playlist_name(playlistId, name)

    if song_indexes_to_remove:
        indexes = sorted([int(i) for i in song_indexes_to_remove], reverse=True)
        for idx in indexes:
            db.remove_track_from_playlist(playlistId, idx)

    if song_ids_to_add:
        tracks_to_add = await _resolve_subsonic_playlist_items(song_ids_to_add, request)
        if tracks_to_add:
            await run_in_threadpool(db.add_tracks_to_playlist, playlistId, tracks_to_add)
    return build_subsonic_response()

@app.api_route("/rest/createPlaylist", methods=["GET", "POST"])
@app.api_route("/rest/createPlaylist.view", methods=["GET", "POST"])
async def sub_create_playlist(request: Request):
    pl_id = request.query_params.get("playlistId")
    name = request.query_params.get("name")
    song_ids = request.query_params.getlist("songId")
    current_user = get_current_user(request)

    if not pl_id and name:
        pl_id = db.create_playlist(name, owner=current_user)
    elif pl_id and name:
        db.update_playlist_name(pl_id, name)

    if not pl_id:
        return build_subsonic_response(error={"code": 10, "message": "Playlist ID or name required."})

    if song_ids:
        tracks_to_add = await _resolve_subsonic_playlist_items(song_ids, request)
        if tracks_to_add:
            await run_in_threadpool(db.add_tracks_to_playlist, pl_id, tracks_to_add)

    pl = db.get_playlist(pl_id)
    return build_subsonic_response({"playlist": format_subsonic_playlist(pl, current_user)})

@app.api_route("/rest/deletePlaylist", methods=["GET", "POST"])
@app.api_route("/rest/deletePlaylist.view", methods=["GET", "POST"])
async def sub_delete_playlist(request: Request, id: str = Query(...)):
    db.delete_playlist(id)
    return build_subsonic_response()    

@app.api_route("/rest/getStructuredLyrics", methods=["GET", "POST"])
@app.api_route("/rest/getStructuredLyrics.view", methods=["GET", "POST"])
async def get_structured_lyrics(request: Request):
    id_str = request.query_params.get("id")
    fmt = request.query_params.get("f", "")
    code = request.query_params.get("code", "")
    quality = request.query_params.get("quality", "")
    
    if request.method == "POST":
        try:
            content_type = request.headers.get("content-type", "")
            if "application/json" in content_type:
                body_json = await request.json()
                id_str = id_str or body_json.get("id")
                fmt = fmt or body_json.get("f", "")
                code = code or body_json.get("code", "")
                quality = quality or body_json.get("quality", "")
            elif "form" in content_type:
                form_data = await request.form()
                id_str = id_str or form_data.get("id")
                fmt = fmt or form_data.get("f", "")
                code = code or form_data.get("code", "")
                quality = quality or form_data.get("quality", "")
        except Exception:
            pass

    if not id_str:
        return build_subsonic_response(error={"code": 10, "message": "ID is required."}, fmt=fmt)

    try:
        real_id = re.sub(r'\D', '', str(id_str))
        code_or_quality = str(code or quality or "").strip()
        is_atmos = (code_or_quality.lower() == "atmos") if code_or_quality else None
        
        raw_lrc_text = await apple_api.get_lyrics(real_id, is_atmos=is_atmos)
        
        if not raw_lrc_text:
            return build_subsonic_response({
                "structuredLyrics": []
            }, fmt=fmt)

        structured_lines = []
        pattern = re.compile(r'^\[(\d{2,}):(\d{2})(?:\.(\d{1,3}))?\](.*)')
        
        for line in raw_lrc_text.split('\n'):
            match = pattern.match(line)
            if match:
                m, s, ms, val = match.groups()
                time_ms = int(m) * 60000 + int(s) * 1000 + int((ms or "00").ljust(3, '0')[:3])
                text_val = val.strip()
                
                if structured_lines and structured_lines[-1]["start"] == time_ms:
                    prev_val = structured_lines[-1]["value"]
                    structured_lines[-1]["value"] = f"{prev_val}_BREAK_{text_val}"
                else:
                    structured_lines.append({"start": time_ms, "value": text_val})
        
        structured_response = {
            "lang": "zh",
            "synced": True,
            "displayOffset": 0,
            "line": structured_lines
        }

        return build_subsonic_response({
            "structuredLyrics": [structured_response]
        }, fmt=fmt)
        
    except Exception as e:
        return build_subsonic_response(error={"code": 0, "message": str(e)}, fmt=fmt)
    
@app.api_route("/rest/ttml.view", methods=["GET", "POST"])
async def custom_lrc_api(request: Request):
    from urllib.parse import unquote_plus
    from difflib import SequenceMatcher
    from fastapi.responses import Response

    empty_lrc = "[00:00.00] \n"
    params = dict(request.query_params)
    id_str = params.get("id", "").strip()
    title = params.get("title", "").strip()
    artist = params.get("artist", "").strip()
    album = params.get("album", "").strip()
    code = params.get("code", "").strip()
    quality = params.get("quality", "").strip()

    if request.method == "POST":
        try:
            content_type = request.headers.get("content-type", "")
            if "application/json" in content_type:
                body_json = await request.json()
                id_str = id_str or str(body_json.get("id", "")).strip()
                title = title or str(body_json.get("title", "")).strip()
                artist = artist or str(body_json.get("artist", "")).strip()
                album = album or str(body_json.get("album", "")).strip()
                code = code or str(body_json.get("code", "")).strip()
                quality = quality or str(body_json.get("quality", "")).strip()
            elif "form" in content_type:
                form_data = await request.form()
                id_str = id_str or str(form_data.get("id", "")).strip()
                title = title or str(form_data.get("title", "")).strip()
                artist = artist or str(form_data.get("artist", "")).strip()
                album = album or str(form_data.get("album", "")).strip()
                code = code or str(form_data.get("code", "")).strip()
                quality = quality or str(form_data.get("quality", "")).strip()
        except Exception:
            pass

    if not id_str or not title or not artist or not album or not code or not quality:
        raw_qs = request.scope.get("query_string", b"").decode("utf-8", errors="ignore")
        if not id_str:
            id_match = re.search(r"(?:^|&)id=([^&]+)", raw_qs)
            if id_match: id_str = unquote_plus(id_match.group(1)).strip()
        if not title:
            t_match = re.search(r"(?:^|&)title=([^&]+)", raw_qs)
            if t_match: title = unquote_plus(t_match.group(1)).strip()
        if not artist:
            a_match = re.search(r"(?:^|&)artist=([^&]+)", raw_qs)
            if a_match: artist = unquote_plus(a_match.group(1)).strip()
        if not album:
            al_match = re.search(r"(?:^|&)album=([^&]+)", raw_qs)
            if al_match: album = unquote_plus(al_match.group(1)).strip()
        if not code:
            c_match = re.search(r"(?:^|&)code=([^&]+)", raw_qs)
            if c_match: code = unquote_plus(c_match.group(1)).strip()
        if not quality:
            q_match = re.search(r"(?:^|&)quality=([^&]+)", raw_qs)
            if q_match: quality = unquote_plus(q_match.group(1)).strip()

    code_or_quality = str(code or quality or "").strip()
    is_atmos = ("atmos" in code_or_quality.lower() or code_or_quality.lower() in ("spatial", "ec-3", "ec3", "ac-4")) if code_or_quality else None

    if title:
        title = re.sub(r'\([TQ]\)\s*', '', title)
    if artist:
        artist = re.sub(r'\([TQ]\)\s*', '', artist)
    if album:
        album = re.sub(r'\([TQ]\)\s*', '', album)

    invalid_vals = {
        "[unknown album]", "unknown album", "未知专辑",
        "[unknown artist]", "unknown artist", "未知歌手",
        "[unknown title]", "unknown title", "未知歌曲"
    }
    if title.strip().lower() in invalid_vals:
        title = ""
    if artist.strip().lower() in invalid_vals:
        artist = ""
    if album.strip().lower() in invalid_vals:
        album = ""

    clean_id_str = str(id_str or "").strip()
    if clean_id_str.startswith("nav_"):
        clean_id_str = clean_id_str[4:]
    if "_ctx_" in clean_id_str:
        clean_id_str = clean_id_str.split("_ctx_", 1)[0]
    real_id = clean_id_str if re.fullmatch(r'\d{5,15}', clean_id_str) else ""

    if not title and not real_id:
        return Response(content=empty_lrc, media_type="text/plain; charset=utf-8")

    def clean(text):
        if not text: return ""
        text = re.sub(r'\(.*?\)|\[.*?\]', '', text)
        return " ".join(text.split()).lower()

    def split_artist_tokens(text):
        return [w for w in re.split(r'[\s/／,，&、;；]+', text) if w]

    target_title, target_artist, target_album = clean(title), clean(artist), clean(album)
    def similarity(a, b): return SequenceMatcher(None, a, b).ratio()

    try:
        client_storefront = None
        headers_param = request.query_params.get("headers", "").strip().lower()
        sf_map = {
            'jp': 'jp', 'ja': 'jp', 'tw': 'tw', 'hant': 'tw', 'hk': 'hk', 'mo': 'mo', 'kr': 'kr', 'ko': 'kr',
            'us': 'us', 'gb': 'gb', 'ca': 'ca', 'au': 'au', 'nz': 'nz', 'sg': 'sg', 'my': 'my', 'in': 'in',
            'fr': 'fr', 'de': 'de', 'ch': 'ch', 'at': 'at', 'es': 'es', 'mx': 'mx', 'ar': 'ar', 'cl': 'cl',
            'co': 'co', 'it': 'it', 'ru': 'ru', 'pt': 'pt', 'br': 'br', 'nl': 'nl', 'se': 'se', 'no': 'no',
            'dk': 'dk', 'fi': 'fi', 'pl': 'pl', 'tr': 'tr', 'id': 'id', 'th': 'th', 'vn': 'vn', 'vi': 'vn',
            'sa': 'sa', 'ae': 'ae', 'cn': 'cn', 'hans': 'cn'
        }

        def parse_sf_from_lang(raw_val):
            for item in raw_val.split(','):
                head = item.split(';', 1)[0].strip()
                for token in head.split():
                    for part in reversed(re.split(r'[-_]', token)):
                        cleaned = re.sub(r'[^a-z0-9]', '', part)
                        if cleaned in sf_map:
                            return sf_map[cleaned]
            m_bcp = re.search(r'(?i)\b[a-z]{2,3}(?:-[a-z]{4})?-([a-z]{2})\b', raw_val)
            if m_bcp:
                return m_bcp.group(1).lower()
            return None

        if headers_param:
            m_hdr = re.search(r'''(?i)(?:accept-language|storefront|locale|lang|region|country)["']?\s*[:=]\s*["']?([^"'\r\n}&]+)''', headers_param)
            if m_hdr:
                client_storefront = parse_sf_from_lang(m_hdr.group(1))
            elif ':' not in headers_param and '=' not in headers_param:
                client_storefront = parse_sf_from_lang(headers_param)

        if not client_storefront and not apple_api.lyrics_lang:
            accept_lang = request.headers.get("accept-language", "").lower()
            if accept_lang:
                client_storefront = parse_sf_from_lang(accept_lang)

        raw_lrc_text = ""
        if real_id:
            raw_lrc_text = await apple_api.get_lyrics(real_id, client_storefront, title=title, artist=artist, is_atmos=is_atmos)
        else:
            search_queries = []
            full_query = f"{title} {artist} {album}".strip()
            if full_query:
                search_queries.append(full_query)
            if target_album:
                short_query = f"{title} {artist}".strip()
                if short_query and short_query not in search_queries:
                    search_queries.append(short_query)

            target_artist_words = split_artist_tokens(target_artist)
            best_id = ""

            for search_query in search_queries:
                search_res = await apple_api.search(search_query, limit=20, types="songs")
                candidates = search_res.get("songs", [])
                if not candidates:
                    continue

                filtered = []
                for s in candidates:
                    artist_names = s.get("attributes", {}).get("artistName", "").lower()
                    if target_artist_words:
                        match_count = sum(1 for w in target_artist_words if w in artist_names)
                        if match_count >= 1: filtered.append(s)

                if not filtered: filtered = candidates

                best_song, best_score = None, 0.0
                for s in filtered:
                    s_attr = s.get("attributes", {})
                    s_name = clean(s_attr.get("name", ""))
                    s_album = clean(s_attr.get("albumName", ""))
                    score = similarity(target_title, s_name)
                    if target_title == s_name: score += 0.5
                    elif target_title in s_name or s_name in target_title: score += 0.2
                    if target_album:
                        if target_album == s_album: score += 0.5
                        elif target_album in s_album or s_album in target_album: score += 0.2
                    cand_id = str(s.get("id", ""))
                    cand_atmos = is_atmos if is_atmos is not None else stream_engine.is_track_atmos(cand_id)
                    if cand_atmos:
                        traits = s_attr.get("audioTraits") or []
                        if any(str(t).lower() in ("atmos", "spatial") for t in traits):
                            score += 0.1
                    if score > best_score: best_score, best_song = score, s

                if best_song and best_score >= 0.55:
                    best_id = str(best_song["id"])
                    break

            if best_id:
                raw_lrc_text = await apple_api.get_lyrics(best_id, client_storefront, title=title, artist=artist, is_atmos=is_atmos)

        if not raw_lrc_text and title:
            raw_lrc_text = await apple_api.netease.search_and_get_lyrics(title, artist)

        if not raw_lrc_text: return Response(content=empty_lrc, media_type="text/plain; charset=utf-8")
        
        final_lrc_text = process_apple_lyrics(raw_lrc_text, '\n')
        
        return Response(content=final_lrc_text, media_type="text/plain; charset=utf-8")
    except Exception as e:
        return Response(content=empty_lrc, media_type="text/plain; charset=utf-8")

@app.api_route("/rest/ttml.view/comment", methods=["GET", "POST"])
async def get_comment_api(request: Request):
    from urllib.parse import unquote

    params = dict(request.query_params)
    raw_qs = request.scope.get("query_string", b"").decode("utf-8", errors="ignore")
    json_body = None
    if request.method == "POST":
        try:
            body_bytes = await request.body()
            if body_bytes:
                parsed = json.loads(body_bytes)
                if isinstance(parsed, dict):
                    json_body = parsed
        except Exception:
            pass

    def extract_raw_param(key: str) -> str:
        prefix = f"{key}="
        for part in raw_qs.split("&"):
            if part.startswith(prefix):
                return unquote(part[len(prefix):])
        return ""

    def get_str_param(keys) -> str:
        if json_body:
            for k in keys:
                val = json_body.get(k)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        for k in keys:
            val = params.get(k)
            if val and val.strip():
                return val.strip()
        for k in keys:
            val = extract_raw_param(k).strip()
            if val:
                return val
        return ""

    def is_invalid_str(val: str) -> bool:
        v = val.strip().lower()
        return not v or v in {
            "[unknown album]",
            "unknown album",
            "[unknown artist]",
            "unknown artist",
            "未知专辑",
            "未知歌手",
            "[unknown title]",
            "unknown title",
            "未知歌曲"
        }

    title = re.sub(r'\([TQ]\)\s*', '', get_str_param(["title", "song_name"]))
    artist = re.sub(r'\([TQ]\)\s*', '', get_str_param(["artist", "singer_name"]))

    start = 0
    raw_start = None
    if json_body:
        raw_start = json_body.get("start") if json_body.get("start") is not None else json_body.get("offset")
    if raw_start is None:
        raw_start = params.get("start") if params.get("start") is not None else params.get("offset")
    if raw_start is not None:
        try:
            start = max(int(raw_start), 0)
        except Exception:
            start = 0

    if is_invalid_str(title):
        return JSONResponse(content={
            "code": 200,
            "msg": "获取成功",
            "body": []
        })
    if is_invalid_str(artist):
        artist = ""

    comments = await apple_api.netease.get_comments(title, artist, start)
    return JSONResponse(content=comments)

@app.api_route("/rest/getTopSongs", methods=["GET", "POST"])
@app.api_route("/rest/getTopSongs.view", methods=["GET", "POST"])
async def get_top_songs(request: Request):
    artist_name = request.query_params.get("artist", "").strip()
    try:
        count = max(int(request.query_params.get("count", 50)), 1)
    except Exception:
        count = 50

    if not artist_name or is_virtual_artist_name(artist_name):
        return build_subsonic_response({"topSongs": {"song": []}})

    try:
        real_id = apple_api.artist_name_id_cache.get(artist_name.lower(), "")
        if not real_id:
            search_res = await apple_api.search(artist_name, limit=10, types="artists")
            artists = search_res.get("artists", [])
            if not artists:
                return build_subsonic_response({"topSongs": {"song": []}})
            target_lower = artist_name.lower()
            matched = next((a for a in artists if str(a.get("attributes", {}).get("name", "")).strip().lower() == target_lower), artists[0])
            real_id = str(matched["id"])
            apple_api.artist_name_id_cache[target_lower] = real_id
        raw_songs = await apple_api.get_artist_top_songs(real_id, limit=count)
        mapped_songs = [map_apple_song(s, request=request) for s in raw_songs[:count]]
        await apple_api.enrich_artists_ids(mapped_songs, wait_timeout=0.0)
        return build_subsonic_response({"topSongs": {"song": mapped_songs}})
    except Exception:
        return build_subsonic_response({"topSongs": {"song": []}})

@app.api_route("/rest/getSimilarSongs", methods=["GET", "POST"])
@app.api_route("/rest/getSimilarSongs.view", methods=["GET", "POST"])
@app.api_route("/rest/getSimilarSongs2", methods=["GET", "POST"])
@app.api_route("/rest/getSimilarSongs2.view", methods=["GET", "POST"])
async def get_similar_songs_all(request: Request):
    id_str = str(request.query_params.get("id", "") or "").strip()
    try:
        count = max(int(request.query_params.get("count", 20)), 1)
    except Exception:
        count = 20

    resp_key = "similarSongs2" if "getSimilarSongs2" in request.url.path else "similarSongs"
    if not id_str or get_virtual_artist_meta(id_str):
        return build_subsonic_response({resp_key: {"song": []}})

    try:
        raw_songs = []
        if id_str.startswith("artist_name_"):
            query_name = id_str.replace("artist_name_", "")
            while "%" in query_name:
                unquoted = urllib.parse.unquote(query_name)
                if unquoted == query_name:
                    break
                query_name = unquoted
            search_res = await apple_api.search(query_name, limit=1, types="artists")
            if search_res.get("artists"):
                real_artist_id = str(search_res["artists"][0]["id"])
                raw_songs = await apple_api.get_artist_top_songs(real_artist_id, limit=count)
        elif id_str.startswith("artist_"):
            real_artist_id = re.sub(r'\D', '', id_str)
            if real_artist_id:
                raw_songs = await apple_api.get_artist_top_songs(real_artist_id, limit=count)
        else:
            clean_id = id_str[len("similar-"):] if id_str.startswith("similar-") else id_str
            if clean_id.startswith("al-"):
                clean_id = clean_id[3:]
            ctx_artist_id = ""
            if "_ctx_" in clean_id:
                clean_id, ctx_artist_id = clean_id.split("_ctx_", 1)
            real_id = re.sub(r'\D', '', clean_id)

            if real_id:
                raw_songs = await apple_api.get_similar_album_songs(real_id, count=count)
                if not raw_songs:
                    try:
                        song_data = await apple_api.get_song_detail(real_id)
                        rels = song_data.get("relationships", {})
                        song_album_id = ""
                        if rels.get("albums", {}).get("data"):
                            song_album_id = str(rels["albums"]["data"][0].get("id", ""))
                        if not song_album_id and song_data.get("attributes", {}).get("url"):
                            m = re.search(r'/album/(?:[^/]+/)?(\d+)', song_data["attributes"]["url"])
                            if m:
                                song_album_id = m.group(1)
                        if song_album_id:
                            raw_songs = await apple_api.get_similar_album_songs(song_album_id, count=count)
                        if not raw_songs and rels.get("artists", {}).get("data"):
                            song_artist_id = str(rels["artists"]["data"][0].get("id", ""))
                            if song_artist_id:
                                raw_songs = await apple_api.get_artist_top_songs(song_artist_id, limit=count)
                    except Exception:
                        pass

            if not raw_songs and ctx_artist_id:
                real_ctx_artist = re.sub(r'\D', '', ctx_artist_id)
                if real_ctx_artist:
                    raw_songs = await apple_api.get_artist_top_songs(real_ctx_artist, limit=count)

        mapped_songs = [map_apple_song(s, request=request) for s in raw_songs[:count]]
        await apple_api.enrich_artists_ids(mapped_songs, wait_timeout=0.0)
        return build_subsonic_response({resp_key: {"song": mapped_songs}})
    except Exception:
        return build_subsonic_response({resp_key: {"song": []}})

@app.api_route("/rest/ttml.view/album", methods=["GET", "POST"])
@app.api_route("/apple_proxy/rest/ttml.view/album", methods=["GET", "POST"])
@app.api_route("/netease_proxy/rest/ttml.view/album", methods=["GET", "POST"])
async def get_album_desc_api(request: Request):
    from urllib.parse import unquote
    from difflib import SequenceMatcher

    params = dict(request.query_params)
    raw_qs = request.scope.get("query_string", b"").decode("utf-8", errors="ignore")
    json_body = None
    if request.method == "POST":
        try:
            body_bytes = await request.body()
            if body_bytes:
                parsed = json.loads(body_bytes)
                if isinstance(parsed, dict):
                    json_body = parsed
        except Exception:
            pass

    def extract_raw_param(key: str) -> str:
        prefix = f"{key}="
        for part in raw_qs.split("&"):
            if part.startswith(prefix):
                return unquote(part[len(prefix):])
        return ""

    def get_str_param(keys) -> str:
        if json_body:
            for k in keys:
                val = json_body.get(k)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        for k in keys:
            val = params.get(k)
            if val and val.strip():
                return val.strip()
        for k in keys:
            val = extract_raw_param(k).strip()
            if val:
                return val
        return ""

    album_id = re.sub(r'\D', '', get_str_param(["id", "album_id", "albumId"]).split("_ctx_")[0])
    album = re.sub(r'\([TQ]\)\s*', '', get_str_param(["album", "album_name", "title", "name"]))
    artist = re.sub(r'\([TQ]\)\s*', '', get_str_param(["artist", "singer_name"]))

    desc = ""
    if album_id:
        desc = await apple_api.get_album_description(album_id)
    elif album:
        def clean(text):
            if not text: return ""
            text = re.sub(r'\(.*?\)|\[.*?\]', '', text)
            return " ".join(text.split()).lower()

        target_album = clean(album)
        target_artist = clean(artist)
        try:
            search_res = await apple_api.search(f"{album} {artist}".strip(), limit=15, types="albums")
            candidates = search_res.get("albums", [])
            best_album, best_score = None, 0.0
            target_artist_words = target_artist.split()
            filtered = []
            for al in candidates:
                ar_name = al.get("attributes", {}).get("artistName", "").lower()
                if target_artist_words and any(w in ar_name for w in target_artist_words):
                    filtered.append(al)
            if not filtered:
                filtered = candidates
            for al in filtered:
                al_name = clean(al.get("attributes", {}).get("name", ""))
                score = SequenceMatcher(None, target_album, al_name).ratio()
                if target_album == al_name: score += 0.5
                elif target_album in al_name or al_name in target_album: score += 0.2
                if score > best_score:
                    best_score, best_album = score, al
            if best_album and best_score >= 0.55:
                desc = await apple_api.get_album_description(str(best_album["id"]), best_album)
        except Exception:
            pass

        if not desc:
            desc = await apple_api.netease.search_and_get_album_desc(album, artist)

    return JSONResponse(content={
        "code": 200,
        "msg": "获取成功",
        "body": {
            "album": album,
            "artist": artist,
            "description": desc,
            "notes": desc
        }
    })

@app.api_route("/rest/ttml.view/artist", methods=["GET", "POST"])
@app.api_route("/apple_proxy/rest/ttml.view/artist", methods=["GET", "POST"])
@app.api_route("/netease_proxy/rest/ttml.view/artist", methods=["GET", "POST"])
async def get_artist_desc_api(request: Request):
    from urllib.parse import unquote
    from difflib import SequenceMatcher

    params = dict(request.query_params)
    raw_qs = request.scope.get("query_string", b"").decode("utf-8", errors="ignore")
    json_body = None
    if request.method == "POST":
        try:
            body_bytes = await request.body()
            if body_bytes:
                parsed = json.loads(body_bytes)
                if isinstance(parsed, dict):
                    json_body = parsed
        except Exception:
            pass

    def extract_raw_param(key: str) -> str:
        prefix = f"{key}="
        for part in raw_qs.split("&"):
            if part.startswith(prefix):
                return unquote(part[len(prefix):])
        return ""

    def get_str_param(keys) -> str:
        if json_body:
            for k in keys:
                val = json_body.get(k)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        for k in keys:
            val = params.get(k)
            if val and val.strip():
                return val.strip()
        for k in keys:
            val = extract_raw_param(k).strip()
            if val:
                return val
        return ""

    artist_id = re.sub(r'\D', '', get_str_param(["id", "artist_id", "artistId"]))
    artist = re.sub(r'\([TQ]\)\s*', '', get_str_param(["artist", "singer_name", "name"]))

    desc = ""
    if artist_id:
        desc = await apple_api.get_artist_description(artist_id)
    elif artist:
        def clean(text):
            if not text: return ""
            text = re.sub(r'\(.*?\)|\[.*?\]', '', text)
            return " ".join(text.split()).lower()

        target_artist = clean(artist)
        try:
            search_res = await apple_api.search(artist, limit=10, types="artists")
            candidates = search_res.get("artists", [])
            best_artist, best_score = None, 0.0
            for ar in candidates:
                ar_name = clean(ar.get("attributes", {}).get("name", ""))
                score = SequenceMatcher(None, target_artist, ar_name).ratio()
                if target_artist == ar_name: score += 0.5
                elif target_artist in ar_name or ar_name in target_artist: score += 0.2
                if score > best_score:
                    best_score, best_artist = score, ar
            if best_artist and best_score >= 0.6:
                desc = await apple_api.get_artist_description(str(best_artist["id"]), best_artist)
        except Exception:
            pass

        if not desc:
            desc = await apple_api.netease.search_and_get_artist_desc(artist)

    return JSONResponse(content={
        "code": 200,
        "msg": "获取成功",
        "body": {
            "artist": artist,
            "description": desc,
            "biography": desc
        }
    })

@app.api_route("/rest/getOpenSubsonicExtensions", methods=["GET", "POST"])
@app.api_route("/rest/getOpenSubsonicExtensions.view", methods=["GET", "POST"])
async def get_open_subsonic_extensions(request: Request):
    return build_subsonic_response({
        "openSubsonicExtensions": [
            {"name": "transcodeOffset", "versions": [1]},
            {"name": "formPost", "versions": [1]},
            {"name": "songLyrics", "versions": [1]}
        ]
    })

@app.api_route("/rest/getTranscodeDecision", methods=["GET", "POST", "HEAD"])
@app.api_route("/rest/getTranscodeDecision.view", methods=["GET", "POST", "HEAD"])
async def get_transcode_decision(request: Request):
    return build_subsonic_response({"transcodeDecision": {"transcode": False}})

@app.api_route("/rest/getVideos", methods=["GET", "POST"])
@app.api_route("/rest/getVideos.view", methods=["GET", "POST"])
async def get_videos(request: Request):
    current_user = get_current_user(request)
    params = dict(request.query_params)
    if request.method == "POST":
        try:
            ct = request.headers.get("content-type", "")
            if "application/json" in ct:
                body = await request.json()
                if isinstance(body, dict):
                    params.update({k: str(v) for k, v in body.items() if v is not None})
            elif "form" in ct:
                form = await request.form()
                for k, v in form.items():
                    params.setdefault(k, str(v))
        except Exception:
            pass

    artist_id = str(params.get("artistId") or "").strip()
    fmt = params.get("f")
    try:
        offset = max(int(params.get("offset") or 0), 0)
    except Exception:
        offset = 0
    size_raw = params.get("size")
    size = None
    if size_raw is not None and str(size_raw).strip() != "":
        try:
            size = max(int(size_raw), 0)
        except Exception:
            size = None

    raw_videos = []
    album_id = "videos"
    try:
        if artist_id:
            real_artist_id = ""
            if artist_id.startswith("artist_name_"):
                q_name = artist_id.replace("artist_name_", "")
                while "%" in q_name:
                    unquoted = urllib.parse.unquote(q_name)
                    if unquoted == q_name:
                        break
                    q_name = unquoted
                sr = await apple_api.search(q_name, limit=1, types="artists")
                if sr.get("artists"):
                    real_artist_id = str(sr["artists"][0]["id"])
            else:
                real_artist_id = re.sub(r'\D', '', artist_id)
            if real_artist_id:
                album_id = f"video_album_{real_artist_id}"
                raw_videos = await apple_api.get_artist_music_videos(real_artist_id)
        else:
            raw_videos = await apple_api.get_featured_music_videos(limit=100)
    except Exception as e:
        return build_subsonic_response(error={"code": 0, "message": str(e)}, fmt=fmt)

    videos_list = [
        format_subsonic_video_item(v, album_id=album_id, track_num=idx + 1, current_user=current_user)
        for idx, v in enumerate(raw_videos)
    ]

    if size is not None:
        videos_list = videos_list[offset:offset + size]
    elif offset > 0:
        videos_list = videos_list[offset:]

    return build_subsonic_response({"videos": {"video": videos_list}}, fmt=fmt)

@app.api_route("/rest/getVideoInfo", methods=["GET", "POST"])
@app.api_route("/rest/getVideoInfo.view", methods=["GET", "POST"])
async def get_video_info(request: Request):
    id_str = request.query_params.get("id")
    fmt = request.query_params.get("f")
    if request.method == "POST" and not id_str:
        try:
            ct = request.headers.get("content-type", "")
            if "application/json" in ct:
                body = await request.json()
                id_str = body.get("id")
                fmt = fmt or body.get("f")
            elif "form" in ct:
                form = await request.form()
                id_str = form.get("id")
                fmt = fmt or form.get("f")
        except Exception:
            pass

    if not id_str:
        return build_subsonic_response(error={"code": 10, "message": "Required parameter is missing."}, fmt=fmt)

    video_info = {
        "id": str(id_str),
        "captions": [],
        "audioTrack": [
            {
                "id": "0",
                "name": "Original (Stereo)",
                "languageCode": "und"
            }
        ],
        "conversion": []
    }
    return build_subsonic_response({"videoInfo": video_info}, fmt=fmt)

def _parse_hls_limits(request: Request) -> Tuple[int, int, bool]:
    raw_br = request.query_params.get("bitRate") or request.query_params.get("maxBitRate")
    try:
        max_br = int(raw_br) if raw_br and int(raw_br) > 0 else 0
    except Exception:
        max_br = 0
    raw_h = request.query_params.get("maxHeight")
    try:
        max_h = int(raw_h) if raw_h and int(raw_h) > 0 else 0
    except Exception:
        max_h = 0
    is_amcfy = is_amcfy_client(request)
    if max_h <= 0 and is_amcfy:
        max_h = 1080
    low_br_param = str(request.query_params.get("lowBr") or "").strip().lower()
    prefer_lowest = is_amcfy or low_br_param in ("1", "true", "yes")
    return max_br, max_h, prefer_lowest

def _build_hls_media_m3u8(prep: dict, base_params: dict, kind: str) -> str:
    segments = prep["playlist"]["segments"]
    max_dur = max(1, int(max((s["duration"] for s in segments), default=6.0) + 0.999))
    init_qs = urllib.parse.urlencode({**base_params, "kind": kind, "idx": "init"})
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:7",
        f"#EXT-X-TARGETDURATION:{max_dur}",
        "#EXT-X-MEDIA-SEQUENCE:0",
        "#EXT-X-PLAYLIST-TYPE:VOD",
        "#EXT-X-INDEPENDENT-SEGMENTS",
        f'#EXT-X-MAP:URI="/rest/hlsSegment.mp4?{init_qs}"'
    ]
    for i, seg in enumerate(segments):
        if seg.get("discontinuity"):
            lines.append("#EXT-X-DISCONTINUITY")
        seg_qs = urllib.parse.urlencode({**base_params, "kind": kind, "idx": str(i)})
        lines.append(f"#EXTINF:{seg['duration']:.6f},")
        lines.append(f"/rest/hlsSegment.m4s?{seg_qs}")
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"

@app.api_route("/rest/hls", methods=["GET", "POST", "HEAD"])
@app.api_route("/rest/hls.m3u8", methods=["GET", "POST", "HEAD"])
@app.api_route("/rest/hls.view", methods=["GET", "POST", "HEAD"])
async def get_hls(request: Request):
    id_str = request.query_params.get("id")
    if not id_str:
        return Response(status_code=400)
    real_id = re.sub(r'\D', '', str(id_str))
    if not real_id:
        return Response(status_code=404)

    if request.method == "HEAD":
        return Response(
            status_code=200,
            media_type="application/vnd.apple.mpegurl",
            headers={"Accept-Ranges": "bytes", "Access-Control-Allow-Origin": "*"}
        )

    max_br, max_h, prefer_lowest = _parse_hls_limits(request)

    try:
        session = await stream_engine.prepare_mv_session(
            real_id,
            max_bitrate=max_br,
            max_height=max_h,
            prefer_lowest_bitrate=prefer_lowest
        )
    except Exception as e:
        print(f"❌ [HLS 准备异常] ID={id_str}: {e}")
        return Response(status_code=503)

    print(
        f"🎬 [MV HLS] ID={real_id} {session.get('width')}x{session.get('height')} "
        f"bw={int(session.get('bandwidth', 0) // 1000)}k ({session.get('codecs')}) "
        f"dur={session.get('duration', 0):.1f}s v_segs={len(session['video']['playlist']['segments'])} "
        f"a_segs={len(session['audio']['playlist']['segments']) if session.get('audio') else 0} "
        f"keys={len(session['video']['keys'])}/{len(session['audio']['keys']) if session.get('audio') else 0}"
    )

    stream_engine.prefetch_mv_hls_segments(session, "video", 0, count=10)
    if session.get("audio") is not None:
        stream_engine.prefetch_mv_hls_segments(session, "audio", 0, count=10)

    base_params = {k: v for k, v in request.query_params.items() if k in ("u", "t", "s", "p", "v", "c")}
    base_params["id"] = str(id_str)
    if max_br > 0:
        base_params["maxBitRate"] = str(max_br)
    if max_h > 0:
        base_params["maxHeight"] = str(max_h)
    if prefer_lowest:
        base_params["lowBr"] = "1"

    if session.get("audio") is None:
        body = _build_hls_media_m3u8(session["video"], base_params, "video")
        return Response(
            content=body,
            media_type="application/vnd.apple.mpegurl",
            headers={"Cache-Control": "no-cache", "Access-Control-Allow-Origin": "*"}
        )

    a_qs = urllib.parse.urlencode({**base_params, "kind": "audio"})
    v_qs = urllib.parse.urlencode({**base_params, "kind": "video"})
    res_part = f",RESOLUTION={session['width']}x{session['height']}" if session.get("width") and session.get("height") else ""
    codecs_part = f',CODECS="{session["codecs"]}"' if session.get("codecs") else ""
    master_lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:7",
        "#EXT-X-INDEPENDENT-SEGMENTS",
        f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="Original",DEFAULT=YES,AUTOSELECT=YES,URI="/rest/hlsTrack.m3u8?{a_qs}"',
        f'#EXT-X-STREAM-INF:BANDWIDTH={session.get("bandwidth", 8000000)}{res_part}{codecs_part},AUDIO="aud",CLOSED-CAPTIONS=NONE',
        f"/rest/hlsTrack.m3u8?{v_qs}"
    ]
    return Response(
        content="\n".join(master_lines) + "\n",
        media_type="application/vnd.apple.mpegurl",
        headers={"Cache-Control": "no-cache", "Access-Control-Allow-Origin": "*"}
    )

@app.api_route("/rest/hlsTrack", methods=["GET", "HEAD"])
@app.api_route("/rest/hlsTrack.m3u8", methods=["GET", "HEAD"])
async def get_hls_track(request: Request):
    id_str = request.query_params.get("id")
    kind = str(request.query_params.get("kind") or "video").strip().lower()
    if not id_str or kind not in ("video", "audio"):
        return Response(status_code=400)
    real_id = re.sub(r'\D', '', str(id_str))
    if not real_id:
        return Response(status_code=404)

    max_br, max_h, prefer_lowest = _parse_hls_limits(request)

    try:
        session = await stream_engine.prepare_mv_session(
            real_id,
            max_bitrate=max_br,
            max_height=max_h,
            prefer_lowest_bitrate=prefer_lowest
        )
    except Exception as e:
        print(f"❌ [HLS 轨道异常] ID={id_str}: {e}")
        return Response(status_code=503)

    prep = session["video"] if kind == "video" else session.get("audio")
    if not prep:
        return Response(status_code=404)

    if request.method == "HEAD":
        return Response(status_code=200, media_type="application/vnd.apple.mpegurl", headers={"Access-Control-Allow-Origin": "*"})

    base_params = {k: v for k, v in request.query_params.items() if k in ("u", "t", "s", "p", "v", "c")}
    base_params["id"] = str(id_str)
    if max_br > 0:
        base_params["maxBitRate"] = str(max_br)
    if max_h > 0:
        base_params["maxHeight"] = str(max_h)
    if prefer_lowest:
        base_params["lowBr"] = "1"

    body = _build_hls_media_m3u8(prep, base_params, kind)
    return Response(
        content=body,
        media_type="application/vnd.apple.mpegurl",
        headers={"Cache-Control": "no-cache", "Access-Control-Allow-Origin": "*"}
    )

@app.api_route("/rest/hlsSegment", methods=["GET", "HEAD"])
@app.api_route("/rest/hlsSegment.mp4", methods=["GET", "HEAD"])
@app.api_route("/rest/hlsSegment.m4s", methods=["GET", "HEAD"])
async def get_hls_segment(request: Request):
    id_str = request.query_params.get("id")
    kind = str(request.query_params.get("kind") or "video").strip().lower()
    idx_str = str(request.query_params.get("idx") or "").strip()
    if not id_str or kind not in ("video", "audio") or not idx_str:
        return Response(status_code=400)
    real_id = re.sub(r'\D', '', str(id_str))
    if not real_id:
        return Response(status_code=404)

    t0 = time.perf_counter()
    max_br, max_h, prefer_lowest = _parse_hls_limits(request)
    media_type = "video/mp4" if kind == "video" else "audio/mp4"
    try:
        session = await stream_engine.prepare_mv_session(
            real_id,
            max_bitrate=max_br,
            max_height=max_h,
            prefer_lowest_bitrate=prefer_lowest
        )
        prep = session["video"] if kind == "video" else session.get("audio")
        if not prep:
            return Response(status_code=404)
        if idx_str == "init":
            stream_engine.prefetch_mv_hls_segments(session, kind, 0, count=10)
            buf = prep["clearInit"]
        else:
            seg_idx = int(idx_str)
            stream_engine.prefetch_mv_hls_segments(session, kind, seg_idx + 1, count=10)
            buf = await stream_engine.decrypt_mv_hls_segment(session, kind, seg_idx)
    except Exception as e:
        print(f"❌ [HLS 分片解密异常] ID={id_str}, kind={kind}, idx={idx_str}: {e}")
        return Response(status_code=503)

    total_len = len(buf)
    range_header = request.headers.get("Range")
    start_byte, end_byte, is_partial, range_ok = _parse_range_header(range_header, total_len)
    if not range_ok:
        return Response(status_code=416, headers={"Content-Range": f"bytes */{total_len}"})

    out_buf = buf[start_byte:end_byte + 1] if is_partial else buf
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(len(out_buf)),
        "Cache-Control": "public, max-age=300",
        "Access-Control-Allow-Origin": "*"
    }
    if is_partial:
        headers["Content-Range"] = f"bytes {start_byte}-{end_byte}/{total_len}"

    if idx_str in ("init", "0", "1", "2"):
        dt_ms = (time.perf_counter() - t0) * 1000.0
        print(
            f"🔎 [MV HTTP] ID={real_id} {kind}[{idx_str}] range={range_header or 'FULL'} "
            f"resp={len(out_buf)}/{total_len} {dt_ms:.1f}ms"
        )

    if request.method == "HEAD":
        return Response(status_code=206 if is_partial else 200, media_type=media_type, headers=headers)
    return Response(content=out_buf, status_code=206 if is_partial else 200, media_type=media_type, headers=headers)

@app.api_route("/rest/{path:path}", methods=["GET", "POST"])
async def catch_all_subsonic_routes(request: Request, path: str):
    return build_subsonic_response()

@app.get("/video.html")
async def serve_video_html():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    mv_html = os.path.join(base_dir, "mv", "video.html")
    if os.path.exists(mv_html):
        return FileResponse(mv_html)
    return Response(status_code=404)

try:
    from navidrome import router as navidrome_router
    app.include_router(navidrome_router)
except ImportError:
    pass

if __name__ == "__main__":
    port = int(APP_CONF.get("PORT", 8880) or 8880)
    print("🚀 Apple Music Navidrome & Subsonic Bridge Starting...")
    print(f"👉 Serving on http://0.0.0.0:{port}")
    uvicorn.run(app, host="0.0.0.0", port=port)

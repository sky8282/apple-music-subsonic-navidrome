import os
import re
import json
import time
import hmac
import base64
import hashlib
import asyncio
import datetime
import urllib.parse

from database import db
from cachetools import LRUCache
from fastapi.concurrency import run_in_threadpool
from fastapi import Body, APIRouter, Request, Query, Response, BackgroundTasks
from fastapi.responses import RedirectResponse, JSONResponse, StreamingResponse, FileResponse
from subsonic import (
    verify_user, 
    NAVIDROME_COVER_MAP, 
    get_current_user,
    apple_api,
    stream_engine,
    refresh_playlist_track_metrics,
    get_virtual_artist_meta,
    get_virtual_artist_cover,
    build_nav_virtual_artists,
    handle_apple_stream,
    handle_feishin_stream_meta,
    handle_feishin_mv_meta,
    handle_feishin_mv_license,
    GLOBAL_STARRED_CACHE,
    GLOBAL_RATING_CACHE,
    resolve_cover_art
)

def apply_starred_status(data, current_user: str):
    user_stars = GLOBAL_STARRED_CACHE.get(current_user, {})
    user_ratings = GLOBAL_RATING_CACHE.get(current_user, {})

    def _inject(obj):
        if isinstance(obj, dict):
            raw_id = str(obj.get("id", "") or "").strip()
            if raw_id:
                base_id = raw_id.split("_ctx_")[0] if "_ctx_" in raw_id else raw_id
                clean_id = base_id.replace("nav_", "").replace("vido_", "").replace("video_", "").replace("mv_", "")
                super_clean = clean_id.replace("artist_name_", "").replace("artist_", "")
                super_clean = re.sub(r'\D', '', super_clean)

                candidates = [raw_id, base_id, clean_id]
                if super_clean:
                    candidates.append(super_clean)
                    if raw_id.startswith("artist_"):
                        candidates.append(f"artist_{super_clean}")

                is_starred = any(cid in user_stars for cid in candidates if cid)
                obj["starred"] = is_starred
                if is_starred:
                    obj["starredAt"] = "2026-01-01T00:00:00.000Z"
                    obj["starred_at"] = "2026-01-01T00:00:00.000Z"

                rating = 0
                for cid in candidates:
                    if cid and cid in user_ratings and user_ratings[cid] is not None:
                        rating = int(user_ratings[cid])
                        break
                obj["userRating"] = rating
                obj["rating"] = rating

            for key in ["albums", "songs", "song", "album", "artist", "similarArtist", "similarArtists"]:
                if key in obj:
                    if isinstance(obj[key], list):
                        for sub in obj[key]:
                            _inject(sub)
                    elif isinstance(obj[key], dict):
                        _inject(obj[key])

    if isinstance(data, list):
        for item in data:
            _inject(item)
    elif isinstance(data, dict):
        _inject(data)

router = APIRouter(prefix="/api")

def create_list_response(data: list, total_count: int, start: int = 0):
    count_in_page = len(data)
    if count_in_page == 0:
        range_str = "items */0"
        total_count = 0
    else:
        current_end_index = start + count_in_page - 1
        if total_count < start + count_in_page:
            total_count = start + count_in_page
        range_str = f"items {start}-{current_end_index}/{total_count}"

    headers = {
        "X-Total-Count": str(total_count),
        "Content-Range": range_str,
        "Access-Control-Expose-Headers": "X-Total-Count, Content-Range"
    }
    return JSONResponse(content=data, headers=headers)

def generate_nav_jwt(username: str) -> str:
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "id": "1",
        "username": username,
        "isAdmin": True,
        "iat": int(time.time()),
        "exp": int(time.time()) + 86400 * 365 
    }
    
    header_b64 = base64.urlsafe_b64encode(json.dumps(header, separators=(',', ':')).encode()).decode().rstrip("=")
    payload_b64 = base64.urlsafe_b64encode(json.dumps(payload, separators=(',', ':')).encode()).decode().rstrip("=")
    
    msg = f"{header_b64}.{payload_b64}"
    secret = b"apple_music_dummy_secret_666"
    sig = hmac.new(secret, msg.encode(), hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).decode().rstrip("=")
    
    return f"{msg}.{sig_b64}"

@router.post("/auth/login")
async def nav_login(request: Request):
    username = ""
    password = ""
    try:
        data = await request.json()
        username = data.get("username", "")
        password = data.get("password", "")
    except: 
        username = request.query_params.get("u", "")
        password = request.query_params.get("p", "")
        
    if not verify_user(username, password=password):
        return Response(content=json.dumps({"error": "Unauthorized"}), status_code=401, media_type="application/json")

    jwt_token = generate_nav_jwt(username)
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

@router.get("/genre")
async def nav_get_genres(
    request: Request, _start: int = Query(0), _end: int = Query(100),
    _sort: str = Query(None), _order: str = Query(None), name: str = Query(None)
):
    raw_genres = await apple_api.get_genres()
    if not raw_genres:
        dummy_genre = {"id": "Apple Music", "name": "Apple Music", "songCount": 999, "albumCount": 999}
        return create_list_response([dummy_genre], 1, _start)

    items = [
        {"id": str(g["id"]), "name": g["name"], "songCount": 999, "albumCount": 999}
        for g in raw_genres
    ]
    if name:
        q = name.strip().lower()
        items = [g for g in items if q in g["name"].lower()]
    if _sort:
        rev = True if str(_order).upper() == "DESC" else False
        try:
            items.sort(key=lambda x: str(x.get(_sort, "")).lower(), reverse=rev)
        except Exception:
            pass
    total_count = len(items)
    end_idx = _end if _end > 0 else total_count
    return create_list_response(items[_start:end_idx], total_count, _start)

@router.get("/radio")
async def nav_get_radios(request: Request, _start: int = Query(0)):
    return create_list_response([], 0, _start)

@router.get("/keepalive/keepalive")
async def nav_keepalive():
    return {"status": "ok"}

@router.get("/tag")
async def nav_get_tags(request: Request, _start: int = Query(0)):
    return create_list_response([], 0, _start)

def is_atmos_traits(traits) -> bool:
    if not traits:
        return False
    return any("atmos" in str(t).lower() or "spatial" in str(t).lower() for t in traits)

def map_nav_album(al: dict, force_artist_name: str = None, force_artist_id: str = None) -> dict:
    attr = al.get("attributes") or {}
    rels = al.get("relationships") or {}
    real_al_id = str(al.get("id") or "0")

    artist_name = str(attr.get("artistName") or force_artist_name or "Unknown Artist")
    parsed_artists = apple_api.parse_artists(
        artist_name,
        (rels.get("artists") or {}).get("data") or [],
        fallback_artist_id=force_artist_id,
        artist_url=attr.get("artistUrl") or ""
    )
    formatted_artist_id = parsed_artists[0]["id"] if parsed_artists else "0"

    ctx_artist_id = force_artist_id.replace("artist_", "") if force_artist_id else ""
    final_id = f"{real_al_id}_ctx_{ctx_artist_id}" if force_artist_id and ctx_artist_id and ctx_artist_id != "0" else real_al_id

    composer_name = str(attr.get("composerName") or "")
    composer_id = ""
    composers_rel = (rels.get("composers") or {}).get("data") or []
    if composers_rel:
        c_real_id = str(composers_rel[0].get("id") or "")
        if c_real_id:
            composer_id = f"artist_{c_real_id}"
        if not composer_name:
            composer_name = str((composers_rel[0].get("attributes") or {}).get("name") or "")

    pic_url = apple_api.format_artwork((attr.get("artwork") or {}).get("url") or "")
    if pic_url:
        NAVIDROME_COVER_MAP[real_al_id] = pic_url
        if force_artist_id:
            NAVIDROME_COVER_MAP[final_id] = pic_url

    release_date = str(attr.get("releaseDate") or "2024-01-01")[:10]
    if len(release_date) < 4:
        release_date = "2024-01-01"
    year_val = 2024
    try:
        year_val = int(release_date[:4])
    except Exception:
        pass
    created_val = f"{release_date}T00:00:00Z"

    genre_names = attr.get("genreNames") or ["Apple Music"]
    album_name = str(attr.get("name") or "Unknown Album")
    track_count = int(attr.get("trackCount") or 1)
    ed_notes = attr.get("editorialNotes") or {}
    desc_text = str(ed_notes.get("standard") or ed_notes.get("short") or "") if isinstance(ed_notes, dict) else str(ed_notes)

    res = {
        "id": final_id, "name": album_name, "title": album_name,
        "artist": artist_name, "artistId": formatted_artist_id,
        "artist_id": formatted_artist_id,
        "albumArtist": artist_name, "albumArtistId": formatted_artist_id,
        "album_artist_id": formatted_artist_id,
        "displayArtist": artist_name, "displayAlbumArtist": artist_name,
        "artists": [dict(a) for a in parsed_artists],
        "albumArtists": [dict(a) for a in parsed_artists],
        "participants": {
            "albumartist": [dict(a) for a in parsed_artists],
            "artist": [dict(a) for a in parsed_artists]
        },
        "composer": composer_name,
        "composerId": composer_id,
        "composer_id": composer_id,
        "coverArt": real_al_id, "cover_art": real_al_id,
        "songCount": track_count, "song_count": track_count,
        "description": desc_text,
        "comment": desc_text,
        "isDir": True, "year": year_val, "minYear": year_val, "maxYear": year_val,
        "originalYear": year_val, "date": release_date, "originalDate": release_date,
        "created": created_val, "createdAt": created_val, "created_at": created_val,
        "updatedAt": created_val, "updated_at": created_val,
        "playDate": created_val, "play_date": created_val, "releaseDate": release_date,
        "genre": genre_names[0], "plays": 0, "playCount": 0, "play_count": 0, "duration": 0
    }

    res["genres"] = [{"id": apple_api.resolve_genre_id(g), "name": g} for g in genre_names]
    res["tags"] = {
        "disctotal": ["1"],
        "genre": genre_names
    }

    if " - EP" in album_name or album_name.endswith(" EP"):
        res["tags"]["releasetype"] = ["ep"]
        res["releaseType"] = "ep"
    elif " - Single" in album_name or album_name.endswith(" Single") or attr.get("isSingle", False):
        if track_count >= 2:
            res["tags"]["releasetype"] = ["ep"]
            res["releaseType"] = "ep"
        else:
            res["tags"]["releasetype"] = ["single"]
            res["releaseType"] = "single"
    else:
        res["tags"]["releasetype"] = ["album"]
        res["releaseType"] = "album"

    audio_traits = attr.get("audioTraits") or []
    if "hi-res-lossless" in audio_traits:
        res["isHiRes"] = True
        res["hires"] = True

    if is_atmos_traits(audio_traits):
        res["codec"] = "atmos"
        
    if attr.get("contentRating") == "explicit":
        res["explicit"] = True
        res["rtng"] = 1
        res["parentalWarning"] = True
        res["explicitStatus"] = "e"
        res["explicitstatus"] = "e"

    if attr.get("isrc"):
        res["isrc"] = str(attr.get("isrc"))
    if attr.get("upc"):
        res["upc"] = str(attr.get("upc"))
        
    return res

def map_nav_song(s: dict, default_album_id: str = "1", force_artist_name: str = None, force_artist_id: str = None, request: Request = None, force_atmos: bool = False, album_artists: list = None, album_artist_name: str = None) -> dict:
    attr = s.get("attributes", {})
    rels = s.get("relationships", {})
    s_id = str(s.get("id", ""))
    
    raw_art_url = attr.get("artwork", {}).get("url", "")
    if not raw_art_url and rels.get("albums", {}).get("data"):
        raw_art_url = rels["albums"]["data"][0].get("attributes", {}).get("artwork", {}).get("url", "")
    pic_url = apple_api.format_artwork(raw_art_url)
    if pic_url: NAVIDROME_COVER_MAP[s_id] = pic_url
    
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

    dur_sec = int(attr.get("durationInMillis", 0)) // 1000
    album_traits = []
    if rels.get("albums", {}).get("data"):
        album_traits = rels["albums"]["data"][0].get("attributes", {}).get("audioTraits", [])
    song_is_atmos = force_atmos or is_atmos_traits(attr.get("audioTraits", [])) or is_atmos_traits(album_traits)
    audio_metrics = stream_engine.estimate_audio_metrics(s_id, attr, force_atmos=song_is_atmos)
    calc_size = audio_metrics["size"]
    calc_bitrate = audio_metrics["bitRate"]
    
    album_id = default_album_id
    if album_id == "1":
        if rels.get("albums", {}).get("data"):
            album_id = str(rels["albums"]["data"][0].get("id", "1"))
            
        if album_id == "1" and attr.get("url"):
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

    release_date = str(attr.get("releaseDate", "2024-01-01"))[:10]
    year_val = 2024
    try: year_val = int(release_date[:4])
    except: pass

    res = {
        "id": s_id, "mediaFileId": s_id, "songId": s_id, "parent": album_id, "isDir": False,
        "title": title, "name": title, 
        "album": attr.get("albumName") or "Unknown Album", "albumId": album_id, "album_id": album_id,
        "artist": artist_name, "artistId": formatted_artist_id, "artist_id": formatted_artist_id,
        "albumArtist": final_album_artist, "albumArtistId": formatted_album_artist_id, "album_artist_id": formatted_album_artist_id,
        "displayArtist": artist_name, "displayAlbumArtist": final_album_artist,
        "artists": [dict(a) for a in parsed_artists],
        "albumArtists": [dict(a) for a in parsed_album_artists],
        "participants": {
            "albumartist": [dict(a) for a in parsed_album_artists],
            "artist": [dict(a) for a in parsed_artists]
        },
        "trackNumber": int(attr.get("trackNumber", 1)), "track_number": int(attr.get("trackNumber", 1)), "track": int(attr.get("trackNumber", 1)),
        "discNumber": int(attr.get("discNumber", 1)), "disc_number": int(attr.get("discNumber", 1)),
        "coverArt": s_id, "cover_art": s_id, "coverUrl": pic_url, "duration": dur_sec,
        "bitRate": calc_bitrate, "bit_rate": calc_bitrate,
        "sampleRate": audio_metrics["sampleRate"], "sample_rate": audio_metrics["sampleRate"],
        "bitDepth": audio_metrics["bitDepth"], "bit_depth": audio_metrics["bitDepth"],
        "channels": audio_metrics["channels"],
        "size": calc_size, "suffix": "m4a", "contentType": "audio/mp4",
        "path": f"https://music.apple.com/song/{s_id}", "type": "music",
        "year": year_val, "releaseDate": release_date,
        "playCount": 0, "play_count": 0,
        "genre": genre_names[0],
        "created": "2026-01-01T00:00:00Z", "createdAt": "2026-01-01T00:00:00Z", "created_at": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z"
    }
    
    res["genres"] = [{"id": apple_api.resolve_genre_id(g), "name": g} for g in genre_names]
    res["tags"] = {
        "disctotal": [str(attr.get("discNumber", 1))],
        "genre": genre_names
    }

    if "hi-res-lossless" in attr.get("audioTraits", []):
        res["isHiRes"] = True
        res["hires"] = True

    if song_is_atmos:
        res["codec"] = "atmos"

    if attr.get("contentRating") == "explicit":
        res["explicit"] = True
        res["rtng"] = 1
        res["parentalWarning"] = True
        res["explicitStatus"] = "e"
        res["explicitstatus"] = "e"

    if attr.get("isrc"):
        res["isrc"] = str(attr.get("isrc"))
    if attr.get("upc"):
        res["upc"] = str(attr.get("upc"))

    composer_name = attr.get("composerName") or attr.get("attribution") or ""
    composers_rel = rels.get("composers", {}).get("data", [])
    if composers_rel and not composer_name:
        composer_name = composers_rel[0].get("attributes", {}).get("name", "")
    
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
            res["work"] = work_info
            res["grouping"] = work_info  
            
        if attr.get("movementName"): res["movementName"] = str(attr.get("movementName"))
        if attr.get("movementNumber"): res["movementNumber"] = int(attr.get("movementNumber"))

    return res

def map_nav_video(v: dict, album_id: str = "video_album_0", force_artist_name: str = None, force_artist_id: str = None, track_num: int = 1) -> dict:
    attr = v.get("attributes", {})
    rels = v.get("relationships", {})
    mv_id = str(v.get("id", ""))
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
    calc_size = video_metrics["size"]
    calc_bitrate = video_metrics["bitRate"]
    release_date = str(attr.get("releaseDate") or "2024-01-01")[:10]
    year_val = 2024
    try: year_val = int(release_date[:4])
    except: pass
    created_val = f"{release_date}T00:00:00Z"

    title = attr.get("name") or f"官方影像_{mv_id}"
    genre_names = attr.get("genreNames") or ["Video"]
    video_url = attr.get("url") or f"https://music.apple.com/{apple_api.storefront}/music-video/{mv_id}"
    cover_id = vido_id if pic_url else (formatted_artist_id if artist_id != "0" else vido_id)

    res = {
        "id": vido_id, "mediaFileId": vido_id, "songId": vido_id,
        "parent": album_id, "isDir": False, "isVideo": True, "hasVideo": True,
        "title": title, "name": title,
        "album": "★ Videos ★", "albumId": album_id, "album_id": album_id,
        "artist": artist_name, "artistId": formatted_artist_id, "artist_id": formatted_artist_id,
        "albumArtist": album_artist, "albumArtistId": formatted_artist_id, "album_artist_id": formatted_artist_id,
        "trackNumber": track_num, "track_number": track_num, "track": track_num,
        "discNumber": 1, "disc_number": 1,
        "coverArt": cover_id, "cover_art": cover_id,
        "duration": dur_sec,
        "contentType": "video/mp4", "suffix": "mp4", "type": "Video", "mediaType": "Video",
        "path": video_url, "size": calc_size,
        "bitRate": calc_bitrate, "bit_rate": calc_bitrate,
        "year": year_val, "releaseDate": release_date,
        "playCount": 0, "play_count": 0,
        "genre": genre_names[0],
        "created": created_val, "createdAt": created_val, "created_at": created_val,
        "updatedAt": created_val, "updated_at": created_val
    }

    res["genres"] = [{"id": apple_api.resolve_genre_id(g), "name": g} for g in genre_names]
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

def map_nav_mv_room_item(item: dict, virtual_artist_id: str = "virtual_artist_mv", virtual_artist_name: str = "MV视频") -> dict:
    if item.get("type") == "albums":
        mapped = map_nav_album(item)
        mapped["albumArtistId"] = virtual_artist_id
        mapped["album_artist_id"] = virtual_artist_id
        return mapped
    attr = item.get("attributes") or {}
    item_id = str(item.get("id") or "")
    pic_url = apple_api.format_artwork((attr.get("artwork") or {}).get("url", ""))
    if pic_url:
        NAVIDROME_COVER_MAP[item_id] = pic_url
    release_date = str(attr.get("releaseDate") or "2026-01-01")[:10]
    year_val = 2026
    try:
        year_val = int(release_date[:4])
    except Exception:
        pass
    created_val = f"{release_date}T00:00:00Z"
    name = str(attr.get("name") or item_id)
    artist_name = str(attr.get("artistName") or virtual_artist_name)
    notes = attr.get("editorialNotes") or {}
    desc = str((notes.get("standard") or notes.get("short") or "") if isinstance(notes, dict) else notes)
    track_count = int(attr.get("trackCount") or 1)
    return {
        "id": item_id, "name": name, "title": name,
        "artist": artist_name, "artistId": virtual_artist_id, "artist_id": virtual_artist_id,
        "albumArtist": virtual_artist_name, "albumArtistId": virtual_artist_id, "album_artist_id": virtual_artist_id,
        "coverArt": item_id, "cover_art": item_id,
        "songCount": track_count, "song_count": track_count,
        "description": desc, "comment": desc, "notes": desc,
        "isDir": True, "year": year_val, "minYear": year_val, "maxYear": year_val,
        "created": created_val, "createdAt": created_val, "created_at": created_val,
        "updatedAt": created_val, "updated_at": created_val,
        "playDate": created_val, "play_date": created_val, "releaseDate": release_date,
        "genre": "Video", "genres": [{"id": "video", "name": "Video"}],
        "tags": {"disctotal": ["1"], "genre": ["Video"], "releasetype": ["album"]},
        "releaseType": "album", "plays": 0, "playCount": 0, "play_count": 0, "duration": 0
    }

@router.get("/album")
async def nav_get_albums(
    request: Request, 
    _start: int = Query(0), _end: int = Query(100),
    _sort: str = Query(None), _order: str = Query(None),
    artist_id: str = Query(None), genre_id: str = Query(None), name: str = Query(None), title: str = Query(None),
    starred: str = Query(None)
):
    current_user = get_current_user(request)
    is_starred_req = starred == "true" or request.query_params.get("starred") == "true"
    if request.query_params.get("_filter"):
        try:
            f_json = json.loads(request.query_params.get("_filter"))
            if str(f_json.get("starred")).lower() == "true":
                is_starred_req = True
            if not genre_id and f_json.get("genre_id"):
                genre_id = str(f_json.get("genre_id"))
        except: pass

    if is_starred_req:
        print(f"[DEBUG-Starred-Album] 开始处理专辑收藏请求. _start={_start}, _end={_end}")
        async def fetch_star_album(item_id):
            try:
                clean_id = item_id.split('_ctx_')[0] if '_ctx_' in item_id else item_id
                if clean_id.startswith("apple_pl_"):
                    pl_id = clean_id[len("apple_pl_"):]
                    pl_data = await apple_api.get_apple_playlist_detail(pl_id)
                    if pl_data and pl_data.get("attributes"):
                        attr = dict(pl_data["attributes"])
                        attr["releaseDate"] = str(attr.get("lastModifiedDate") or "2026-01-01")[:10]
                        attr["trackCount"] = len(pl_data.get("tracks") or []) or 1
                        mapped = map_nav_mv_room_item({"id": clean_id, "type": "mv_playlist", "attributes": attr})
                        mapped["id"] = item_id
                        return mapped
                elif clean_id.startswith("virtual_mv_room_"):
                    room_item = await apple_api.get_mv_room_videos(clean_id[len("virtual_mv_room_"):])
                    if room_item:
                        mapped = map_nav_mv_room_item(room_item)
                        mapped["id"] = item_id
                        return mapped
                else:
                    real_id = re.sub(r'\D', '', clean_id)
                    if real_id:
                        al = await apple_api.get_album_detail(real_id)
                        if al: 
                            mapped = map_nav_album(al)
                            mapped["id"] = item_id
                            return mapped
            except Exception as e:
                print(f"[DEBUG-Starred-Album] 获取专辑 {item_id} 失败: {e}")
                
            return {
                "id": item_id, "name": "未知专辑", "title": "未知专辑",
                "artist": "Unknown Artist", "artistId": "0",
                "albumArtist": "Unknown Artist", "albumArtistId": "0",
                "coverArt": item_id, "cover_art": item_id,
                "songCount": 1, "song_count": 1, "isDir": True,
                "year": 2024, "created": "2026-01-01T00:00:00Z"
            }
            
        user_stars = GLOBAL_STARRED_CACHE.get(current_user, {})
        starred_ids = [k for k, v in user_stars.items() if v == "album"]
        
        tasks = [fetch_star_album(k) for k in starred_ids]
        results = await asyncio.gather(*tasks)
        albums = [r for r in results if r]
        
        apply_starred_status(albums, current_user)
        
        if _sort:
            sort_key = _sort
            if sort_key == "recently_added": sort_key = "created"
            elif sort_key == "max_year": sort_key = "year"
            rev = True if str(_order).upper() == "DESC" else False
            try: albums.sort(key=lambda x: str(x.get(sort_key, "")), reverse=rev)
            except Exception as e: pass

        total_count = len(albums)
        end_idx = _end if _end > 0 else total_count
        sliced_albums = albums[_start:end_idx]
        await apple_api.enrich_artists_ids(sliced_albums, wait_timeout=0.0)

        return create_list_response(sliced_albums, total_count, _start)

    albums = []
    
    try:
        original_artist_id = artist_id
        if artist_id and artist_id != "0":
            if artist_id.startswith("similar-"):
                source_album_id = re.sub(r'\D', '', artist_id[len("similar-"):].split("_ctx_")[0])
                if not source_album_id:
                    return create_list_response([], 0, _start)

                similar_albums_raw = await apple_api.get_similar_albums(source_album_id)
                if _sort:
                    rev = (_order == "DESC")
                    try:
                        if _sort in ("max_year", "year", "releaseDate"):
                            similar_albums_raw.sort(key=lambda x: x.get("attributes", {}).get("releaseDate", "0"), reverse=rev)
                        elif _sort in ("name", "title"):
                            similar_albums_raw.sort(key=lambda x: str(x.get("attributes", {}).get("name", "")).lower(), reverse=rev)
                    except: pass

                total_similar = len(similar_albums_raw)
                end_idx = _end if _end > 0 else total_similar
                sliced = similar_albums_raw[_start:end_idx]
                for al in sliced:
                    albums.append(map_nav_album(al))

                await apple_api.enrich_artists_ids(albums, wait_timeout=0.0)
                apply_starred_status(albums, current_user)
                return create_list_response(albums, total_similar, _start)

            v_meta = get_virtual_artist_meta(artist_id)
            if v_meta:
                if v_meta["type"] == "mv":
                    mv_items_raw = await apple_api.get_mv_room_items()
                    group_top = [x for x in mv_items_raw if x.get("roomPriority", 1) == 0]
                    group_rest = [x for x in mv_items_raw if x.get("roomPriority", 1) != 0]
                    if _sort:
                        rev = (_order == "DESC")
                        try:
                            if _sort in ("max_year", "year", "releaseDate"):
                                group_top.sort(key=lambda x: x.get("attributes", {}).get("releaseDate", "0"), reverse=rev)
                                group_rest.sort(key=lambda x: x.get("attributes", {}).get("releaseDate", "0"), reverse=rev)
                            elif _sort in ("name", "title"):
                                group_top.sort(key=lambda x: str(x.get("attributes", {}).get("name", "")).lower(), reverse=rev)
                                group_rest.sort(key=lambda x: str(x.get("attributes", {}).get("name", "")).lower(), reverse=rev)
                        except Exception:
                            pass
                    ordered_mv_items = group_top + group_rest
                    total_mv = len(ordered_mv_items)
                    end_idx = _end if _end > 0 else total_mv
                    for item in ordered_mv_items[_start:end_idx]:
                        albums.append(map_nav_mv_room_item(item, virtual_artist_id=v_meta["id"], virtual_artist_name=v_meta["name"]))
                    apply_starred_status(albums, current_user)
                    return create_list_response(albums, total_mv, _start)

                atmos_albums_raw = await apple_api.get_atmos_albums()
                if _sort:
                    rev = (_order == "DESC")
                    try:
                        if _sort in ("max_year", "year", "releaseDate"):
                            atmos_albums_raw = sorted(atmos_albums_raw, key=lambda x: x.get("attributes", {}).get("releaseDate", "0"), reverse=rev)
                        elif _sort in ("name", "title"):
                            atmos_albums_raw = sorted(atmos_albums_raw, key=lambda x: str(x.get("attributes", {}).get("name", "")).lower(), reverse=rev)
                    except: pass

                total_atmos = len(atmos_albums_raw)
                end_idx = _end if _end > 0 else total_atmos
                sliced = atmos_albums_raw[_start:end_idx]
                for al in sliced:
                    albums.append(map_nav_album(al))

                await apple_api.enrich_artists_ids(albums, wait_timeout=0.0)
                apply_starred_status(albums, current_user)
                return create_list_response(albums, total_atmos, _start)

            if artist_id.startswith("artist_name_"):
                query_name = artist_id.replace("artist_name_", "")
                while "%" in query_name:
                    unquoted = urllib.parse.unquote(query_name)
                    if unquoted == query_name: break
                    query_name = unquoted
                
                search_res = await apple_api.search(query_name, limit=1, types="artists")
                if search_res.get("artists"):
                    artist_id = f"artist_{search_res['artists'][0]['id']}"
                else:
                    return create_list_response([], 0, _start)

            real_artist_id = re.sub(r'\D', '', artist_id)
            artist_info, all_albums_raw, artist_videos = await asyncio.gather(
                apple_api.get_artist_detail(real_artist_id),
                apple_api.get_artist_albums(real_artist_id, limit=100),
                apple_api.get_artist_music_videos(real_artist_id),
                return_exceptions=True
            )
            if isinstance(artist_info, Exception) or not isinstance(artist_info, dict):
                artist_info = {}
            if isinstance(all_albums_raw, Exception) or not isinstance(all_albums_raw, list):
                all_albums_raw = []
            if isinstance(artist_videos, Exception) or not isinstance(artist_videos, list):
                artist_videos = []

            target_name = artist_info.get("attributes", {}).get("name", "") if artist_info else ""
            valid_albums = list(all_albums_raw)
            has_videos = bool(artist_videos)
            total_artist_albums = len(valid_albums) + (1 if has_videos else 0)

            if _sort:
                rev = (_order == "DESC")
                try:
                    valid_albums.sort(key=lambda x: x.get("attributes", {}).get("releaseDate", "0"), reverse=rev)
                except Exception:
                    pass

            if has_videos:
                if _start == 0:
                    virtual_mv_album_id = f"virtual_mv_album_{real_artist_id}"
                    pic_url = apple_api.format_artwork(artist_info.get("attributes", {}).get("artwork", {}).get("url", "")) if artist_info else ""
                    if pic_url:
                        NAVIDROME_COVER_MAP[virtual_mv_album_id] = pic_url
                    video_count = len(artist_videos)
                    video_duration = sum(int(v.get("attributes", {}).get("durationInMillis", 0)) // 1000 for v in artist_videos)
                    albums.append({
                        "id": virtual_mv_album_id, "name": "★ Videos ★", "title": "★ Videos ★",
                        "artist": target_name or "Artist", "artistId": original_artist_id, "artist_id": original_artist_id,
                        "albumArtist": target_name or "Artist", "albumArtistId": original_artist_id, "album_artist_id": original_artist_id,
                        "coverArt": virtual_mv_album_id, "cover_art": virtual_mv_album_id,
                        "songCount": video_count, "song_count": video_count, "duration": video_duration, "isDir": True,
                        "year": 2099, "maxYear": 2099, "minYear": 2099, "releaseDate": "2099-01-01",
                        "created": "2099-01-01T00:00:00Z", "createdAt": "2099-01-01T00:00:00Z", "created_at": "2099-01-01T00:00:00Z",
                        "updatedAt": "2099-01-01T00:00:00Z", "updated_at": "2099-01-01T00:00:00Z", "description": "Apple Music 精选MV", "genre": "Video"
                    })
                    end_idx = max(_end - 1, 0) if _end > 0 else len(valid_albums)
                    sliced = valid_albums[0:end_idx]
                else:
                    start_adj = max(_start - 1, 0)
                    end_adj = max(_end - 1, 0) if _end > 0 else len(valid_albums)
                    sliced = valid_albums[start_adj:end_adj]
            else:
                end_idx = _end if _end > 0 else len(valid_albums)
                sliced = valid_albums[_start:end_idx]
            for al in sliced:
                albums.append(map_nav_album(al, force_artist_name=target_name or "Unknown Artist", force_artist_id=original_artist_id))

            await apple_api.enrich_artists_ids(albums, wait_timeout=0.0)
            apply_starred_status(albums, current_user)
            return create_list_response(albums, total_artist_albums, _start)

        if genre_id:
            content = await apple_api.get_genre_content(genre_id)
            genre_albums_raw = list(content.get("albums") or [])
            genre_videos_raw = list(content.get("videos") or [])
            curator_id = content.get("curator_id") or ""
            genre_name = content.get("name") or genre_id

            if _sort:
                rev = (_order == "DESC")
                try:
                    if _sort in ("max_year", "year", "releaseDate"):
                        genre_albums_raw.sort(key=lambda x: x.get("attributes", {}).get("releaseDate", "0"), reverse=rev)
                    elif _sort in ("name", "title"):
                        genre_albums_raw.sort(key=lambda x: str(x.get("attributes", {}).get("name", "")).lower(), reverse=rev)
                except: pass

            all_items = []
            if genre_videos_raw and curator_id:
                virtual_mv_genre_id = f"virtual_mv_genre_{curator_id}"
                pic_url = ""
                for v in genre_videos_raw:
                    pic_url = apple_api.format_artwork(v.get("attributes", {}).get("artwork", {}).get("url", ""))
                    if pic_url:
                        break
                if not pic_url:
                    pic_url = content.get("cover") or ""
                if pic_url:
                    NAVIDROME_COVER_MAP[virtual_mv_genre_id] = pic_url
                video_duration = sum(int(v.get("attributes", {}).get("durationInMillis", 0)) // 1000 for v in genre_videos_raw)
                all_items.append({
                    "id": virtual_mv_genre_id, "name": "★ Videos ★", "title": "★ Videos ★",
                    "artist": genre_name, "artistId": "0", "artist_id": "0",
                    "albumArtist": genre_name, "albumArtistId": "0", "album_artist_id": "0",
                    "coverArt": virtual_mv_genre_id, "cover_art": virtual_mv_genre_id,
                    "songCount": len(genre_videos_raw), "song_count": len(genre_videos_raw),
                    "duration": video_duration, "isDir": True,
                    "year": 2099, "maxYear": 2099, "minYear": 2099, "releaseDate": "2099-01-01",
                    "created": "2099-01-01T00:00:00Z", "createdAt": "2099-01-01T00:00:00Z", "created_at": "2099-01-01T00:00:00Z",
                    "updatedAt": "2099-01-01T00:00:00Z", "updated_at": "2099-01-01T00:00:00Z",
                    "playDate": "2099-01-01T00:00:00Z", "play_date": "2099-01-01T00:00:00Z",
                    "description": f"{genre_name} 精选MV", "genre": "Video",
                    "genres": [{"id": str(curator_id), "name": genre_name}],
                    "tags": {"disctotal": ["1"], "genre": [genre_name], "releasetype": ["album"]},
                    "releaseType": "album", "plays": 0, "playCount": 0, "play_count": 0
                })

            for al in genre_albums_raw:
                all_items.append(map_nav_album(al))

            total_genre = len(all_items)
            end_idx = _end if _end > 0 else total_genre
            albums = all_items[_start:end_idx]
            await apple_api.enrich_artists_ids(albums, wait_timeout=0.0)
            apply_starred_status(albums, current_user)
            return create_list_response(albums, total_genre, _start)
            
        search_query = name or title
        if search_query:
            data = await apple_api.search(search_query, limit=50)
            all_albums = data.get("albums", [])
            end_idx = _end if _end > 0 else len(all_albums)
            sliced = all_albums[_start:end_idx]
            for al in sliced: albums.append(map_nav_album(al))
            await apple_api.enrich_artists_ids(albums, wait_timeout=0.0)
            apply_starred_status(albums, current_user)
            return create_list_response(albums, len(all_albums), _start)
            
        else:
            if apple_api._genres_mem is None:
                await apple_api.get_genres()
            classical_albums = list(await apple_api.get_top_100_albums())
            if _sort:
                rev = str(_order).upper() != "ASC"
                try:
                    if _sort in ("release_date", "releaseDate", "max_year", "year", "original_date", "recently_added"):
                        classical_albums.sort(
                            key=lambda x: str((x.get("attributes") or {}).get("releaseDate") or "1970"),
                            reverse=rev
                        )
                    elif _sort in ("name", "title"):
                        classical_albums.sort(
                            key=lambda x: str((x.get("attributes") or {}).get("name") or "").lower(),
                            reverse=(str(_order).upper() == "DESC")
                        )
                except Exception:
                    pass
            total_len = len(classical_albums)

            end_idx = _end if _end > 0 else total_len
            sliced_items = classical_albums[_start:end_idx]
            for al in sliced_items:
                albums.append(map_nav_album(al))
            await apple_api.enrich_artists_ids(albums, wait_timeout=0.0)
            apply_starred_status(albums, current_user)
            return create_list_response(albums, total_len, _start)

    except Exception as e:
        print(f"[Navidrome] nav_get_albums 异常: {e}")
        return create_list_response([], 0, _start)

@router.get("/album/{id}")
async def nav_get_album_detail(request: Request, id: str):
    current_user = get_current_user(request)
    print(f"🐛 [DEBUG nav_get_album_detail] 进入路由，接收到请求 id: {id}")

    if id == "1":
        print(f"🐛 [DEBUG nav_get_album_detail] ID 为 1, 返回默认错误字典")
        return {"id": "1", "name": "请在 Feishin 中强制刷新/清理缓存", "artist": "缓存过时", "songCount": 0, "songs": [], "coverArt": "1"}

    if id.startswith("virtual_mv_album_") or id.startswith("video_album_"):
        real_artist_id = id.replace("virtual_mv_album_", "").replace("video_album_", "")
        display_artist = "Artist"
        try:
            art = await apple_api.get_artist_detail(real_artist_id)
            display_artist = art.get("attributes", {}).get("name", "Artist")
            pic_url = apple_api.format_artwork(art.get("attributes", {}).get("artwork", {}).get("url", ""))
            if pic_url: NAVIDROME_COVER_MAP[id] = pic_url
        except: pass

        videos_raw = await apple_api.get_artist_music_videos(real_artist_id)
        nav_videos = [
            map_nav_video(v, album_id=id, force_artist_name=display_artist, force_artist_id=f"artist_{real_artist_id}", track_num=idx + 1)
            for idx, v in enumerate(videos_raw)
        ]
        total_duration = sum(v.get("duration", 0) for v in nav_videos)
        total_size = sum(v.get("size", 0) for v in nav_videos)

        res = {
            "id": id, "name": "★ Videos ★", "title": "★ Videos ★",
            "artist": display_artist, "artistId": f"artist_{real_artist_id}", "artist_id": f"artist_{real_artist_id}",
            "albumArtist": display_artist, "albumArtistId": f"artist_{real_artist_id}", "album_artist_id": f"artist_{real_artist_id}",
            "coverArt": id, "cover_art": id,
            "songCount": len(nav_videos), "song_count": len(nav_videos), "duration": total_duration, "size": total_size, "isDir": True,
            "year": 2099, "maxYear": 2099, "minYear": 2099, "releaseDate": "2099-01-01",
            "created": "2099-01-01T00:00:00Z", "createdAt": "2099-01-01T00:00:00Z", "created_at": "2099-01-01T00:00:00Z",
            "updatedAt": "2099-01-01T00:00:00Z", "updated_at": "2099-01-01T00:00:00Z", 
            "description": "Apple Music 精选MV", "genre": "Video",
            "songs": nav_videos
        }
        apply_starred_status(res, current_user)
        return res

    if id.startswith("apple_pl_"):
        pl_id = id[len("apple_pl_"):]
        pl_data = await apple_api.get_apple_playlist_detail(pl_id)
        attr = pl_data.get("attributes") or {}
        pl_name = str(attr.get("name") or pl_id)
        curator = str(attr.get("curatorName") or "Apple Music")
        pic_url = apple_api.format_artwork((attr.get("artwork") or {}).get("url", ""))
        if pic_url:
            NAVIDROME_COVER_MAP[id] = pic_url
        tracks_raw = pl_data.get("tracks") or []
        nav_tracks = []
        for idx, t in enumerate(tracks_raw):
            if not isinstance(t, dict) or not t.get("attributes"):
                continue
            if t.get("type") == "music-videos":
                item = map_nav_video(t, album_id=id, track_num=idx + 1)
                item["album"] = pl_name
                nav_tracks.append(item)
            else:
                item = map_nav_song(t, default_album_id=id, request=request)
                item["trackNumber"] = idx + 1
                item["track_number"] = idx + 1
                item["track"] = idx + 1
                nav_tracks.append(item)
        notes = attr.get("editorialNotes") or attr.get("description") or {}
        desc = re.sub(r'<[^>]+>', '', str((notes.get("standard") or notes.get("short") or "") if isinstance(notes, dict) else notes)).strip()
        rel_date = str(attr.get("lastModifiedDate") or "2026-01-01")[:10]
        year_val = 2026
        try:
            year_val = int(rel_date[:4])
        except Exception:
            pass
        created_val = f"{rel_date}T00:00:00Z"
        res = {
            "id": id, "name": pl_name, "title": pl_name,
            "artist": curator, "artistId": "virtual_artist_mv", "artist_id": "virtual_artist_mv",
            "albumArtist": "MV视频", "albumArtistId": "virtual_artist_mv", "album_artist_id": "virtual_artist_mv",
            "coverArt": id, "cover_art": id,
            "songCount": len(nav_tracks), "song_count": len(nav_tracks),
            "duration": sum(s.get("duration", 0) for s in nav_tracks),
            "size": sum(s.get("size", 0) for s in nav_tracks),
            "isDir": True, "year": year_val, "maxYear": year_val, "minYear": year_val, "releaseDate": rel_date,
            "created": created_val, "createdAt": created_val, "created_at": created_val,
            "updatedAt": created_val, "updated_at": created_val,
            "description": desc, "comment": desc, "notes": desc,
            "genre": "Video", "songs": nav_tracks
        }
        apply_starred_status(res, current_user)
        return res

    if id.startswith("virtual_mv_room_"):
        room_id = id[len("virtual_mv_room_"):]
        room_item = await apple_api.get_mv_room_videos(room_id)
        attr = room_item.get("attributes") or {}
        room_name = str(attr.get("name") or "★ Videos ★")
        pic_url = apple_api.format_artwork((attr.get("artwork") or {}).get("url", ""))
        if pic_url:
            NAVIDROME_COVER_MAP[id] = pic_url
        videos_raw = room_item.get("videos") or []
        nav_videos = [
            map_nav_video(v, album_id=id, track_num=idx + 1)
            for idx, v in enumerate(videos_raw)
        ]
        for v in nav_videos:
            v["album"] = room_name
        desc = str((attr.get("editorialNotes") or {}).get("standard") or f"Apple Music MV视频 ({len(nav_videos)})")
        rel_date = str(attr.get("releaseDate") or "2026-01-01")[:10]
        year_val = 2026
        try:
            year_val = int(rel_date[:4])
        except Exception:
            pass
        created_val = f"{rel_date}T00:00:00Z"
        res = {
            "id": id, "name": room_name, "title": room_name,
            "artist": "MV视频", "artistId": "virtual_artist_mv", "artist_id": "virtual_artist_mv",
            "albumArtist": "MV视频", "albumArtistId": "virtual_artist_mv", "album_artist_id": "virtual_artist_mv",
            "coverArt": id, "cover_art": id,
            "songCount": len(nav_videos), "song_count": len(nav_videos),
            "duration": sum(v.get("duration", 0) for v in nav_videos),
            "size": sum(v.get("size", 0) for v in nav_videos),
            "isDir": True, "year": year_val, "maxYear": year_val, "minYear": year_val, "releaseDate": rel_date,
            "created": created_val, "createdAt": created_val, "created_at": created_val,
            "updatedAt": created_val, "updated_at": created_val,
            "description": desc, "comment": desc, "notes": desc,
            "genre": "Video", "songs": nav_videos
        }
        apply_starred_status(res, current_user)
        return res

    if id.startswith("virtual_mv_genre_"):
        curator_id = id[len("virtual_mv_genre_"):]
        content = await apple_api.get_genre_content(curator_id)
        videos_raw = content.get("videos") or []
        genre_name = content.get("name") or "Apple Music"
        pic_url = ""
        for v in videos_raw:
            pic_url = apple_api.format_artwork(v.get("attributes", {}).get("artwork", {}).get("url", ""))
            if pic_url:
                break
        if not pic_url:
            pic_url = content.get("cover") or ""
        if pic_url:
            NAVIDROME_COVER_MAP[id] = pic_url

        nav_videos = [
            map_nav_video(v, album_id=id, track_num=idx + 1)
            for idx, v in enumerate(videos_raw)
        ]
        total_duration = sum(v.get("duration", 0) for v in nav_videos)
        total_size = sum(v.get("size", 0) for v in nav_videos)

        res = {
            "id": id, "name": "★ Videos ★", "title": "★ Videos ★",
            "artist": genre_name, "artistId": "0", "artist_id": "0",
            "albumArtist": genre_name, "albumArtistId": "0", "album_artist_id": "0",
            "coverArt": id, "cover_art": id,
            "songCount": len(nav_videos), "song_count": len(nav_videos), "duration": total_duration, "size": total_size, "isDir": True,
            "year": 2099, "maxYear": 2099, "minYear": 2099, "releaseDate": "2099-01-01",
            "created": "2099-01-01T00:00:00Z", "createdAt": "2099-01-01T00:00:00Z", "created_at": "2099-01-01T00:00:00Z",
            "updatedAt": "2099-01-01T00:00:00Z", "updated_at": "2099-01-01T00:00:00Z",
            "description": f"{genre_name} 精选MV", "genre": "Video",
            "songs": nav_videos
        }
        apply_starred_status(res, current_user)
        return res

    ctx_artist_name = None
    ctx_artist_id = None
    real_id = id
    
    if "_ctx_" in id:
        real_id, artist_id_part = id.split("_ctx_")
        ctx_artist_id = f"artist_{artist_id_part}"
        try:
            art_data = await apple_api.get_artist_detail(artist_id_part)
            ctx_artist_name = art_data.get("attributes", {}).get("name")
        except: pass

    try:
        print(f"🐛 [DEBUG nav_get_album_detail] 准备调用 API 获取专辑详情，数字 ID: {real_id}")
        album_data = await apple_api.get_album_detail(real_id)
        tracks_data = album_data.get("relationships", {}).get("tracks", {}).get("data", [])
        album_is_atmos = is_atmos_traits(album_data.get("attributes", {}).get("audioTraits", [])) or any(
            is_atmos_traits(s.get("attributes", {}).get("audioTraits", [])) for s in tracks_data
        )
        
        al_mapped = map_nav_album(album_data, force_artist_name=ctx_artist_name, force_artist_id=ctx_artist_id)
        nav_songs = [
            map_nav_song(
                s,
                default_album_id=id,
                force_artist_name=ctx_artist_name,
                force_artist_id=ctx_artist_id,
                request=request,
                force_atmos=album_is_atmos,
                album_artists=al_mapped.get("albumArtists"),
                album_artist_name=al_mapped.get("albumArtist")
            )
            for s in tracks_data
        ]
        if album_is_atmos:
            al_mapped["codec"] = "atmos"
        
        al_mapped["id"] = id
        al_mapped["songCount"] = len(nav_songs)
        al_mapped["duration"] = sum(s.get("duration", 0) for s in nav_songs)
        al_mapped["size"] = sum(s.get("size", 0) for s in nav_songs)
        al_mapped["songs"] = nav_songs
        await apple_api.enrich_artists_ids(al_mapped)
        
        print(f"🐛 [DEBUG nav_get_album_detail] 专辑歌曲提取完成，共 {len(nav_songs)} 首")
        
        current_desc = await apple_api.get_album_description(real_id, album_data)
        if current_desc:
            al_mapped["description"] = current_desc
            al_mapped["comment"] = current_desc
            al_mapped["notes"] = current_desc
        else:
            al_mapped["description"] = ""
            al_mapped["comment"] = ""

        apply_starred_status(al_mapped, current_user)
        
        print(f"✅ [DEBUG nav_get_album_detail] 即将返回给框架的数据结构 (前 100 字符): {str(al_mapped)[:100]}...")
        print(f"🔍 [DEBUG nav_get_album_detail] 检查字典内容: notes 长度: {len(al_mapped.get('notes',''))}, keys: {list(al_mapped.keys())}")
        return al_mapped
    except Exception as e: 
        print(f"❌ [DEBUG nav_get_album_detail] 发生未捕获异常: {e}")
        return {"id": id, "name": "加载失败/专辑不存在", "songs": [], "songCount": 0, "coverArt": "1"}

@router.get("/artist")
async def nav_search_artists(
    request: Request, _start: int = Query(0), _end: int = Query(100), 
    name: str = Query(None), starred: str = Query(None), role: str = Query(None)
):
    current_user = get_current_user(request)
    is_starred_req = starred == "true" or request.query_params.get("starred") == "true"
    if request.query_params.get("_filter"):
        try:
            f_json = json.loads(request.query_params.get("_filter"))
            if str(f_json.get("starred")).lower() == "true":
                is_starred_req = True
        except: pass

    if is_starred_req:
        print(f"[DEBUG-Starred-Artist] 开始处理歌手收藏请求. _start={_start}, _end={_end}")
        async def fetch_star_artist(item_id):
            try:
                v_meta = get_virtual_artist_meta(item_id)
                if v_meta:
                    pic_url = await get_virtual_artist_cover(v_meta["id"])
                    return {
                        "id": item_id, "name": v_meta["name"],
                        "coverArt": item_id, "cover_art": item_id,
                        "artistImageUrl": pic_url,
                        "smallImageUrl": pic_url, "mediumImageUrl": pic_url,
                        "largeImageUrl": pic_url, "albumCount": 1, "album_count": 1
                    }
                if item_id.startswith("artist_name_"):
                    query_name = item_id.replace("artist_name_", "")
                    while "%" in query_name:
                        unquoted = urllib.parse.unquote(query_name)
                        if unquoted == query_name: break
                        query_name = unquoted
                    search_res = await apple_api.search(query_name, limit=1, types="artists")
                    if search_res.get("artists"):
                        art = search_res["artists"][0]
                        attr = art.get("attributes", {})
                        pic_url = apple_api.format_artwork(attr.get("artwork", {}).get("url", ""))
                        return {
                            "id": item_id, "name": attr.get("name", "Unknown"),
                            "coverArt": item_id, "cover_art": item_id,
                            "artistImageUrl": pic_url, 
                            "smallImageUrl": pic_url, "mediumImageUrl": pic_url, 
                            "largeImageUrl": pic_url, "albumCount": 1, "album_count": 1
                        }
                else:
                    clean_id = item_id.split('_ctx_')[0] if '_ctx_' in item_id else item_id
                    real_id = re.sub(r'\D', '', clean_id)
                    if real_id:
                        art = await apple_api.get_artist_detail(real_id)
                        if art:
                            attr = art.get("attributes", {})
                            pic_url = apple_api.format_artwork(attr.get("artwork", {}).get("url", ""))
                            return {
                                "id": item_id, "name": attr.get("name", "Unknown"),
                                "coverArt": item_id, "cover_art": item_id,
                                "artistImageUrl": pic_url, 
                                "smallImageUrl": pic_url, "mediumImageUrl": pic_url, 
                                "largeImageUrl": pic_url, "albumCount": 1, "album_count": 1
                            }
            except Exception as e:
                print(f"[DEBUG-Starred-Artist] 获取歌手 {item_id} 失败: {e}")
                
            return {
                "id": item_id, "name": "未知歌手 (数据加载失败)",
                "coverArt": item_id, "cover_art": item_id,
                "albumCount": 1, "album_count": 1
            }

        user_stars = GLOBAL_STARRED_CACHE.get(current_user, {})
        starred_ids = [k for k, v in user_stars.items() if v == "artist"]
        
        tasks = [fetch_star_artist(k) for k in starred_ids]
        results = await asyncio.gather(*tasks)
        artists = [r for r in results if r]
        
        apply_starred_status(artists, current_user)
        
        _sort = request.query_params.get("_sort")
        _order = request.query_params.get("_order")
        if _sort:
            rev = True if str(_order).upper() == "DESC" else False
            try: artists.sort(key=lambda x: str(x.get(_sort, "")), reverse=rev)
            except Exception as e: pass

        total_count = len(artists)
        end_idx = _end if _end > 0 else total_count
        sliced_artists = artists[_start:end_idx]
        
        return create_list_response(sliced_artists, total_count, _start)

    artists = []
    try:
        if name:
            matched_virtual = build_nav_virtual_artists(name)
            data = await apple_api.search(name, limit=50)
            all_artists = data.get("artists", [])
            mapped_search = []
            
            for art in all_artists:
                attr = art.get("attributes", {})
                art_id = str(art["id"])
                pic_url = apple_api.format_artwork(attr.get("artwork", {}).get("url", ""))
                if pic_url: NAVIDROME_COVER_MAP[f"artist_{art_id}"] = pic_url
                mapped_search.append({
                    "id": f"artist_{art_id}", "name": attr.get("name", "Unknown"),
                    "coverArt": f"artist_{art_id}", "cover_art": f"artist_{art_id}",
                    "artistImageUrl": pic_url, 
                    "smallImageUrl": pic_url, "mediumImageUrl": pic_url, 
                    "largeImageUrl": pic_url, "albumCount": 1, "album_count": 1
                })
            combined = matched_virtual + mapped_search
            end_idx = _end if _end > 0 else len(combined)
            artists = combined[_start:end_idx]
            apply_starred_status(artists, current_user)
            return create_list_response(artists, 500000, _start)

        v_artists = build_nav_virtual_artists()
        apply_starred_status(v_artists, current_user)
        _sort = request.query_params.get("_sort")
        _order = request.query_params.get("_order")
        if _sort:
            rev = True if str(_order).upper() == "DESC" else False
            try: v_artists.sort(key=lambda x: str(x.get(_sort, "")), reverse=rev)
            except Exception: pass
        total_v = len(v_artists)
        end_idx = _end if _end > 0 else total_v
        return create_list_response(v_artists[_start:end_idx], total_v, _start)
    except Exception as e:
        return create_list_response([], 500000, _start)

@router.get("/artist/{id}")
async def nav_get_artist_detail(request: Request, id: str):
    current_user = get_current_user(request)
    print(f"🐛 [DEBUG nav_get_artist_detail] 进入路由，接收到请求 id: {id}")
    
    if not id or id == "0":
        print(f"🐛 [DEBUG nav_get_artist_detail] ID 为空或0，直接返回默认字典。")
        return {"id": id, "name": "未知歌手", "biography": "", "smallImageUrl": "", "mediumImageUrl": "", "largeImageUrl": "", "coverArt": id, "similarArtist": [], "similarArtists": []}

    if id.startswith("similar-"):
        source_album_id = re.sub(r'\D', '', id[len("similar-"):].split("_ctx_")[0])
        album_name = ""
        pic_url = NAVIDROME_COVER_MAP.get(id) or NAVIDROME_COVER_MAP.get(source_album_id) or ""
        desc = ""
        if source_album_id:
            try:
                album_data = await apple_api.get_album_detail(source_album_id)
                attr = album_data.get("attributes", {})
                album_name = attr.get("name", "")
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
        display_name = f"相似专辑 - {album_name}" if album_name else "相似专辑"
        final_desc = desc or (f"与《{album_name}》相似的专辑" if album_name else "相似专辑推荐")
        res = {
            "id": id, "name": display_name, "biography": final_desc, "description": final_desc, "notes": final_desc,
            "smallImageUrl": pic_url, "mediumImageUrl": pic_url, "largeImageUrl": pic_url,
            "image_url": pic_url, "coverArt": id,
            "albumCount": 1, "album_count": 1, "songCount": 0, "song_count": 0,
            "similarArtist": [], "similarArtists": []
        }
        apply_starred_status(res, current_user)
        return res

    v_meta = get_virtual_artist_meta(id)
    if v_meta:
        pic_url = await get_virtual_artist_cover(v_meta["id"])
        if pic_url:
            NAVIDROME_COVER_MAP[id] = pic_url
            NAVIDROME_COVER_MAP[f"ar-{id}"] = pic_url
        if v_meta["type"] == "mv":
            mv_items = await apple_api.get_mv_room_items()
            desc = f"Apple Music 独家音乐会与 MV 播放列表 ({len(mv_items)})"
            album_count = len(mv_items)
        else:
            atmos_albums = await apple_api.get_atmos_albums()
            desc = f"Apple Music 杜比全景声专辑 ({len(atmos_albums)})"
            album_count = len(atmos_albums)
        res = {
            "id": id, "name": v_meta["name"], "biography": desc, "description": desc, "notes": desc,
            "smallImageUrl": pic_url, "mediumImageUrl": pic_url, "largeImageUrl": pic_url,
            "image_url": pic_url, "coverArt": id,
            "albumCount": album_count, "album_count": album_count, "songCount": 0, "song_count": 0,
            "similarArtist": [], "similarArtists": []
        }
        apply_starred_status(res, current_user)
        return res
        
    try:
        if id.startswith("artist_name_"):
            query_name = id.replace("artist_name_", "")
            while "%" in query_name:
                unquoted = urllib.parse.unquote(query_name)
                if unquoted == query_name: break
                query_name = unquoted
                
            print(f"🐛 [DEBUG nav_get_artist_detail] ID 为名称形式，执行搜索: {query_name}")
            search_res = await apple_api.search(query_name, limit=1, types="artists")
            if search_res.get("artists"):
                real_id = str(search_res["artists"][0]["id"])
                id = f"artist_{real_id}"
                print(f"🐛 [DEBUG nav_get_artist_detail] 名称搜索成功，映射为真实 ID: {id}")
            else:
                print(f"🐛 [DEBUG nav_get_artist_detail] 名称搜索失败，返回默认结构。")
                return {"id": id, "name": query_name, "biography": "未找到该歌手详细信息", "coverArt": id, "similarArtist": [], "similarArtists": []}

        real_id = re.sub(r'\D', '', id)
        print(f"🐛 [DEBUG nav_get_artist_detail] 准备调用 API 获取歌手详情，数字 ID: {real_id}")
        artist_data = await apple_api.get_artist_detail(real_id)
        
        if not artist_data or "attributes" not in artist_data:
            print(f"🐛 [DEBUG nav_get_artist_detail] API 返回数据无效或为空，返回错误默认结构。")
            return {"id": id, "name": "未知歌手/ID过时", "biography": "请尝试重新搜索该歌手以更新 ID", "coverArt": id, "similarArtist": [], "similarArtists": []}
        
        attr = artist_data.get("attributes", {})
        name = attr.get("name", "未知歌手")
        
        artwork = attr.get("artwork") or {}
        pic_url = apple_api.format_artwork(artwork.get("url", ""))

        desc, similar_artists = await asyncio.gather(
            apple_api.get_artist_description(real_id, artist_data),
            apple_api.get_similar_artists(real_id, name)
        )
        if not desc:
            desc = "暂无简介"
        
        for art in similar_artists:
            if art.get("largeImageUrl"): NAVIDROME_COVER_MAP[art["id"]] = art["largeImageUrl"]
            
        res = {
            "id": id, "name": name, "biography": desc, "description": desc, "notes": desc, 
            "smallImageUrl": pic_url, "mediumImageUrl": pic_url, "largeImageUrl": pic_url, 
            "image_url": pic_url, "coverArt": f"artist_{real_id}", 
            "albumCount": 1, "album_count": 1, "songCount": 50, "song_count": 50,
            "similarArtist": similar_artists, "similarArtists": similar_artists
        }
        
        apply_starred_status(res, current_user)
        
        print(f"✅ [DEBUG nav_get_artist_detail] 即将返回给框架的数据结构 (前 100 字符): {str(res)[:100]}...")
        print(f"🔍 [DEBUG nav_get_artist_detail] 检查字典内容: id存在: {'id' in res}, biography长度: {len(res.get('biography',''))}, keys: {list(res.keys())}")
        
        return res
    except Exception as e:
        print(f"❌ [DEBUG nav_get_artist_detail] 发生未捕获异常: {e}")
        return Response(status_code=503, content=f"Internal Server Error: {str(e)}")

@router.get("/artist/{id}/image")
async def nav_get_artist_image(id: str):
    try:
        clean_id = id[3:] if id.startswith("ar-") else id
        if id in NAVIDROME_COVER_MAP:
            return RedirectResponse(NAVIDROME_COVER_MAP[id])
        if clean_id in NAVIDROME_COVER_MAP:
            return RedirectResponse(NAVIDROME_COVER_MAP[clean_id])
        if clean_id.startswith("similar-"):
            source_album_id = re.sub(r'\D', '', clean_id[len("similar-"):].split("_ctx_")[0])
            if source_album_id:
                pic_url = NAVIDROME_COVER_MAP.get(source_album_id, "")
                if not pic_url:
                    al = await apple_api.get_album_detail(source_album_id)
                    pic_url = apple_api.format_artwork(al.get("attributes", {}).get("artwork", {}).get("url", ""))
                if pic_url:
                    NAVIDROME_COVER_MAP[id] = pic_url
                    NAVIDROME_COVER_MAP[clean_id] = pic_url
                    NAVIDROME_COVER_MAP[source_album_id] = pic_url
                    return RedirectResponse(pic_url)
            return Response(status_code=404)
        v_meta = get_virtual_artist_meta(clean_id)
        if v_meta:
            pic_url = await get_virtual_artist_cover(v_meta["id"])
            if pic_url:
                NAVIDROME_COVER_MAP[id] = pic_url
                NAVIDROME_COVER_MAP[clean_id] = pic_url
                return RedirectResponse(pic_url)
            return Response(status_code=404)
        real_id = re.sub(r'\D', '', clean_id)
        artist_data = await apple_api.get_artist_detail(real_id)
        pic_url = apple_api.format_artwork(artist_data.get("attributes", {}).get("artwork", {}).get("url", ""))
        if pic_url:
            return RedirectResponse(pic_url)
    except: pass
    return Response(status_code=404)   
    
@router.get("/album/{id}/image")
@router.get("/song/{id}/image")
@router.get("/playlist/{id}/image")
async def nav_get_media_image(id: str, request: Request):
    path = request.url.path
    hint = "album" if "/album/" in path else ("song" if "/song/" in path else "playlist")
    return await resolve_cover_art(request, id_override=id, hint_type=hint)
        
@router.get("/song")
async def nav_search_songs(
    request: Request, _start: int = Query(0), _end: int = Query(100), 
    title: str = Query(None), name: str = Query(None), 
    album_id: str = Query(None), album_artist_id: str = Query(None),
    artist_id: str = Query(None), genre_id: str = Query(None), starred: str = Query(None)
):
    current_user = get_current_user(request)
    is_starred_req = starred == "true" or request.query_params.get("starred") == "true"
    if request.query_params.get("_filter"):
        try:
            f_json = json.loads(request.query_params.get("_filter"))
            if str(f_json.get("starred")).lower() == "true":
                is_starred_req = True
            if not genre_id and f_json.get("genre_id"):
                genre_id = str(f_json.get("genre_id"))
        except: pass

    if is_starred_req:
        print(f"[DEBUG-Starred-Song] 🟢 开始处理单曲收藏请求. _start={_start}, _end={_end}")
        async def fetch_star_song(item_id):
            try:
                clean_id = item_id.split('_ctx_')[0] if '_ctx_' in item_id else item_id
                real_id = re.sub(r'\D', '', clean_id)
                if real_id:
                    if clean_id.startswith(("vido_", "video_", "mv_", "nmv_")):
                        mv_data = await apple_api.get_music_video_detail(real_id)
                        if mv_data and mv_data.get("attributes"):
                            rels = mv_data.get("relationships", {})
                            mv_artist_id = ""
                            if rels.get("artists", {}).get("data"):
                                mv_artist_id = str(rels["artists"]["data"][0].get("id", ""))
                            mv_album_id = f"virtual_mv_album_{mv_artist_id}" if mv_artist_id else "video_album_0"
                            mapped = map_nav_video(mv_data, album_id=mv_album_id)
                            mapped["id"] = item_id
                            mapped["mediaFileId"] = item_id
                            mapped["songId"] = item_id
                            return mapped
                    else:
                        s = await apple_api.get_song_detail(real_id)
                        if s: 
                            mapped = map_nav_song(s, request=request)
                            mapped["id"] = item_id
                            mapped["mediaFileId"] = item_id
                            mapped["songId"] = item_id
                            return mapped
            except Exception as e:
                print(f"[DEBUG-Starred-Song] ❌ 获取单曲 {item_id} 发生异常: {e}")
                
            return {
                "id": item_id, "mediaFileId": item_id, "songId": item_id,
                "title": "未知单曲", "name": "未知单曲", 
                "album": "Unknown Album", "albumId": "1", "album_id": "1",
                "artist": "Unknown Artist", "artistId": "0", "artist_id": "0",
                "coverArt": item_id, "cover_art": item_id,
                "isDir": False, "duration": 300, "type": "music"
            }

        user_stars = GLOBAL_STARRED_CACHE.get(current_user, {})
        starred_ids = [k for k, v in user_stars.items() if v == "song"]
        
        tasks = [fetch_star_song(k) for k in starred_ids]
        results = await asyncio.gather(*tasks)
        songs = [r for r in results if r]
        
        apply_starred_status(songs, current_user)
        
        _sort = request.query_params.get("_sort")
        _order = request.query_params.get("_order")
        if _sort:
            rev = True if str(_order).upper() == "DESC" else False
            try: songs.sort(key=lambda x: str(x.get(_sort, "")), reverse=rev)
            except Exception as e: pass

        total_count = len(songs)
        end_idx = _end if _end > 0 else total_count
        sliced_songs = songs[_start:end_idx]
        
        return create_list_response(sliced_songs, total_count, _start)

    songs = []
    try:
        if album_id and (album_id.startswith("virtual_mv_album_") or album_id.startswith("video_album_")):
            real_artist_id = album_id.replace("virtual_mv_album_", "").replace("video_album_", "")
            display_artist = "Artist"
            try:
                art = await apple_api.get_artist_detail(real_artist_id)
                display_artist = art.get("attributes", {}).get("name", "Artist")
            except: pass

            videos_raw = await apple_api.get_artist_music_videos(real_artist_id)
            total_videos = len(videos_raw)
            end_idx = _end if _end > 0 else total_videos
            sliced_videos = videos_raw[_start:end_idx]
            for idx, v in enumerate(sliced_videos):
                songs.append(
                    map_nav_video(v, album_id=album_id, force_artist_name=display_artist, force_artist_id=f"artist_{real_artist_id}", track_num=_start + idx + 1)
                )
            apply_starred_status(songs, current_user)
            return create_list_response(songs, total_videos, _start)

        if album_id and album_id.startswith("apple_pl_"):
            pl_id = album_id[len("apple_pl_"):]
            pl_data = await apple_api.get_apple_playlist_detail(pl_id)
            pl_name = str((pl_data.get("attributes") or {}).get("name") or pl_id)
            tracks_raw = [t for t in (pl_data.get("tracks") or []) if isinstance(t, dict) and t.get("attributes")]
            total_pl = len(tracks_raw)
            end_idx = _end if _end > 0 else total_pl
            for idx, t in enumerate(tracks_raw[_start:end_idx]):
                tnum = _start + idx + 1
                if t.get("type") == "music-videos":
                    item = map_nav_video(t, album_id=album_id, track_num=tnum)
                    item["album"] = pl_name
                    songs.append(item)
                else:
                    item = map_nav_song(t, default_album_id=album_id, request=request)
                    item["trackNumber"] = tnum
                    item["track_number"] = tnum
                    item["track"] = tnum
                    songs.append(item)
            apply_starred_status(songs, current_user)
            return create_list_response(songs, total_pl, _start)

        if album_id and album_id.startswith("virtual_mv_room_"):
            room_id = album_id[len("virtual_mv_room_"):]
            room_item = await apple_api.get_mv_room_videos(room_id)
            room_name = str((room_item.get("attributes") or {}).get("name") or "★ Videos ★")
            videos_raw = room_item.get("videos") or []
            total_videos = len(videos_raw)
            end_idx = _end if _end > 0 else total_videos
            for idx, v in enumerate(videos_raw[_start:end_idx]):
                item = map_nav_video(v, album_id=album_id, track_num=_start + idx + 1)
                item["album"] = room_name
                songs.append(item)
            apply_starred_status(songs, current_user)
            return create_list_response(songs, total_videos, _start)

        if album_id and album_id.startswith("virtual_mv_genre_"):
            curator_id = album_id[len("virtual_mv_genre_"):]
            content = await apple_api.get_genre_content(curator_id)
            videos_raw = content.get("videos") or []
            total_videos = len(videos_raw)
            end_idx = _end if _end > 0 else total_videos
            sliced_videos = videos_raw[_start:end_idx]
            for idx, v in enumerate(sliced_videos):
                songs.append(map_nav_video(v, album_id=album_id, track_num=_start + idx + 1))
            apply_starred_status(songs, current_user)
            return create_list_response(songs, total_videos, _start)

        if album_id:
            if album_id == "1": return create_list_response([], 0, _start)
            
            real_album_id = album_id.split("_ctx_")[0] if "_ctx_" in album_id else album_id
            ctx_artist_id = f"artist_{album_id.split('_ctx_')[1]}" if "_ctx_" in album_id else None
            
            album_data = await apple_api.get_album_detail(real_album_id)
            tracks_data = album_data.get("relationships", {}).get("tracks", {}).get("data", [])
            album_is_atmos = is_atmos_traits(album_data.get("attributes", {}).get("audioTraits", []))
            
            album_attr = album_data.get("attributes", {})
            album_rels = album_data.get("relationships", {})
            album_artist_name = album_attr.get("artistName") or "Unknown Artist"
            album_artists_list = apple_api.parse_artists(
                album_artist_name,
                album_rels.get("artists", {}).get("data", []),
                fallback_artist_id=ctx_artist_id,
                artist_url=album_attr.get("artistUrl", "")
            )
            fallback_artist_id = album_artists_list[0]["id"] if album_artists_list else ctx_artist_id

            end_idx = _end if _end > 0 else len(tracks_data)
            sliced_songs = tracks_data[_start:end_idx]

            for s in sliced_songs:
                songs.append(
                    map_nav_song(
                        s,
                        default_album_id=album_id,
                        force_artist_id=fallback_artist_id,
                        request=request,
                        force_atmos=album_is_atmos,
                        album_artists=album_artists_list,
                        album_artist_name=album_artist_name
                    )
                )

            await apple_api.enrich_artists_ids(songs, wait_timeout=0.0)
            apply_starred_status(songs, current_user)
            return create_list_response(songs, len(tracks_data), _start)
                        
        target_artist_id = artist_id if artist_id and artist_id != "0" else album_artist_id
        if target_artist_id and target_artist_id != "0":
            if target_artist_id.startswith("similar-") or get_virtual_artist_meta(target_artist_id):
                return create_list_response([], 0, _start)

            real_artist_id = ""
            art_name = ""
            if target_artist_id.startswith("artist_name_"):
                art_name = target_artist_id.replace("artist_name_", "")
                while "%" in art_name:
                    unquoted = urllib.parse.unquote(art_name)
                    if unquoted == art_name: break
                    art_name = unquoted
                search_res = await apple_api.search(art_name, limit=1, types="artists")
                if search_res.get("artists"):
                    real_artist_id = str(search_res["artists"][0]["id"])
            else:
                real_artist_id = re.sub(r'\D', '', target_artist_id)

            all_songs = await apple_api.get_artist_top_songs(real_artist_id, limit=100) if real_artist_id else []
            if not all_songs:
                if not art_name and real_artist_id:
                    art = await apple_api.get_artist_detail(real_artist_id)
                    art_name = art.get("attributes", {}).get("name", "Unknown")
                if art_name:
                    data = await apple_api.search(art_name, limit=50)
                    all_songs = data.get("songs", [])

            total_top = len(all_songs)
            end_idx = _end if _end > 0 else total_top
            sliced_songs = all_songs[_start:end_idx]
            for idx, s in enumerate(sliced_songs):
                mapped_song = map_nav_song(s, request=request)
                rank_plays = max(total_top - (_start + idx), 1)
                mapped_song["playCount"] = rank_plays
                mapped_song["play_count"] = rank_plays
                mapped_song["albumArtistId"] = target_artist_id
                mapped_song["album_artist_id"] = target_artist_id
                songs.append(mapped_song)
            
            apply_starred_status(songs, current_user)
            return create_list_response(songs, total_top, _start)

        if genre_id:
            content, all_songs = await asyncio.gather(
                apple_api.get_genre_content(genre_id),
                apple_api.get_genre_songs(genre_id, limit=max(_end, 50))
            )
            curator_id = content.get("curator_id") or ""
            mv_album_id = f"virtual_mv_genre_{curator_id}" if curator_id else "video_album_0"
            videos_raw = content.get("videos") or []
            combined = [
                map_nav_video(v, album_id=mv_album_id, track_num=idx + 1)
                for idx, v in enumerate(videos_raw)
            ]
            for s in all_songs:
                combined.append(map_nav_song(s, request=request))
            total_gs = len(combined)
            end_idx = _end if _end > 0 else total_gs
            songs = combined[_start:end_idx]
            apply_starred_status(songs, current_user)
            return create_list_response(songs, total_gs, _start)
            
        search_query = title or name
        if search_query:
            data = await apple_api.search(search_query, limit=50)
            all_songs = data.get("songs", [])
            end_idx = _end if _end > 0 else len(all_songs)
            sliced_songs = all_songs[_start:end_idx]
            for s in sliced_songs:
                songs.append(map_nav_song(s, request=request))

            await apple_api.enrich_artists_ids(songs, wait_timeout=0.0)
            apply_starred_status(songs, current_user)
            return create_list_response(songs, len(all_songs), _start)
            
        return create_list_response([], 200, _start)
    except Exception as e:
        print(f"❌ [Navidrome] 获取单曲/搜索失败: {e}")
        return create_list_response([], 200, _start)

@router.get("/song/{id}")
async def nav_get_song_detail(request: Request, id: str):
    current_user = get_current_user(request)
    if id.startswith(("mv_", "vido_", "video_", "nmv_")):
        real_mv_id = re.sub(r'\D', '', id)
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
                    video_obj = map_nav_video(mv_data, album_id=album_id)
                    video_obj["id"] = id
                    video_obj["mediaFileId"] = id
                    video_obj["songId"] = id
                    apply_starred_status(video_obj, current_user)
                    return video_obj
            except: pass
        fallback_metrics = stream_engine.estimate_video_metrics(real_mv_id, {"durationInMillis": 300000})
        display_artist, title_str = "Unknown Artist", f"官方影像_{real_mv_id}"
        return {
            "id": id, "mediaFileId": id, "songId": id,
            "isDir": False, "isVideo": True, "hasVideo": True,
            "title": title_str, "name": title_str,
            "album": "★ Videos ★", "album_id": "video_album_0", "albumId": "video_album_0",
            "artist": display_artist, "artist_id": f"artist_{real_mv_id}", "artistId": f"artist_{real_mv_id}",
            "coverArt": id, "cover_art": id, 
            "duration": 300, 
            "contentType": "video/mp4", "suffix": "mp4",
            "type": "Video", "mediaType": "Video",
            "path": f"https://music.apple.com/{apple_api.storefront}/music-video/{real_mv_id}",
            "size": fallback_metrics["size"], "bitRate": fallback_metrics["bitRate"], "bit_rate": fallback_metrics["bitRate"]
        }

    try:
        real_id = re.sub(r'\D', '', id)
        if not real_id: return Response(status_code=404)
        
        song_data = await apple_api.get_song_detail(real_id)
        await stream_engine.ensure_audio_metrics(real_id, song_data)
        song_obj = map_nav_song(song_data, request=request)
        await apple_api.enrich_artists_ids(song_obj)
            
        try:
            code_or_quality = str(request.query_params.get("code") or request.query_params.get("quality") or "").strip()
            is_atmos = (code_or_quality.lower() == "atmos") if code_or_quality else None
            lrc_text = await apple_api.get_lyrics(real_id, title=song_obj.get("title", ""), artist=song_obj.get("artist", ""), is_atmos=is_atmos)
            if lrc_text:
                ua = str(request.headers.get("user-agent", "")).lower()
                client_c = str(request.query_params.get("c", "")).lower()
                x_nd_client = str(request.headers.get("x-nd-client", "")).lower()
                
                is_feishin = "feishin" in ua or "feishin" in client_c or "feishin" in x_nd_client
                is_symfonium = "symfonium" in ua or "symfonium" in client_c or "symfonium" in x_nd_client
                
                pattern = re.compile(r'^\[(\d{2,}):(\d{2})(?:\.(\d{1,3}))?\](.*)')
                merged_lines = []
                for line in lrc_text.split('\n'):
                    match = pattern.match(line)
                    if match:
                        m, s, ms, val = match.groups()
                        ms_val = int((ms or "00").ljust(3, '0')[:3])
                        time_ms = int(m) * 60000 + int(s) * 1000 + ms_val
                        text_val = val.strip()
                        
                        if merged_lines and merged_lines[-1]["start"] == time_ms:
                            prev_val = merged_lines[-1]["value"]
                            has_zh_prev = any('\u4e00' <= c <= '\u9fff' for c in prev_val)
                            has_zh_curr = any('\u4e00' <= c <= '\u9fff' for c in text_val)
                            
                            separator = '_BREAK_' if is_feishin else '\u2028'
                            if is_symfonium:
                                separator = '\n'
                            
                            if has_zh_curr and not has_zh_prev:
                                merged_lines[-1]["value"] = f"{prev_val}{separator}{text_val}"
                            elif has_zh_prev and not has_zh_curr:
                                merged_lines[-1]["value"] = f"{text_val}{separator}{prev_val}"
                            else:
                                merged_lines[-1]["value"] = f"{prev_val}{separator}{text_val}"
                        else:
                            time_tag = f"[{m}:{s}.{ms or '00'}]"
                            merged_lines.append({"start": time_ms, "value": text_val, "tag": time_tag})
                    else:
                        if line.strip():
                            merged_lines.append({"start": -1, "value": line.strip(), "tag": ""})

                if is_symfonium:
                    clean_lines = [{"start": item["start"], "value": item["value"]} for item in merged_lines if item["start"] != -1]
                    if clean_lines:
                        song_obj["lyrics"] = json.dumps([{"lang": "Apple Music", "line": clean_lines}], ensure_ascii=False)
                else:
                    rebuilt_lrc = []
                    for item in merged_lines:
                        if item["start"] == -1:
                            rebuilt_lrc.append(item["value"])
                        else:
                            rebuilt_lrc.append(f"{item['tag']}{item['value']}")
                    song_obj["lyrics"] = '\n'.join(rebuilt_lrc)
        except Exception as e:
            print(f"[歌词解析警告] ID {real_id} 歌词解析跳过: {e}")
            
        apply_starred_status(song_obj, current_user)
        #print(f"✅  [Navidrome DEBUG] 单曲详情获取完成并注入状态: {id}")
        return song_obj
            
    except Exception as e:
        print(f"❌ [nav_get_song_detail 404 错误] ID {id} 获取失败: {type(e).__name__}: {e}")
        return Response(status_code=404)

@router.get("/song/{id}/lyrics")
async def nav_get_song_lyrics(id: str, request: Request):
    print(f"🎵 [Navidrome Lyrics API] 请求歌词 ID: {id}")
    try:
        real_id = re.sub(r'\D', '', id)
        if not real_id:
            return Response(status_code=404)
        
        code_or_quality = str(request.query_params.get("code") or request.query_params.get("quality") or "").strip()
        is_atmos = (code_or_quality.lower() == "atmos") if code_or_quality else None
        raw_lrc_text = await apple_api.get_lyrics(real_id, is_atmos=is_atmos)
        
        if not raw_lrc_text:
            return JSONResponse({"id": id, "lyrics": [], "structuredLyrics": []})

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

        return JSONResponse({
            "id": id,
            "structuredLyrics": [structured_response]
        })
        
    except Exception as e:
        print(f"❌ [Navidrome Lyrics API Error]: {e}")
        return Response(status_code=500)

@router.api_route("/song/{id}/file", methods=["GET", "HEAD"])
async def nav_play_song(request: Request, background_tasks: BackgroundTasks, id: str):
    is_video = id.startswith(("vido_", "video_", "nmv_", "mv_"))
    try:
        real_id = re.sub(r'\D', '', str(id))
        if not real_id: return Response(status_code=404)
        return await handle_apple_stream(request, real_id, background_tasks, is_video=is_video)
    except Exception as e: 
        print(f"❌ [Navidrome 解密异常] ID={id}: {e}")
        return Response(status_code=503)

@router.get("/song/{id}/stream-meta")
async def nav_song_stream_meta(request: Request, id: str):
    is_video = id.startswith(("vido_", "video_", "nmv_", "mv_"))
    try:
        real_id = re.sub(r'\D', '', str(id))
        if not real_id: return Response(status_code=404)
        return await handle_feishin_stream_meta(request, real_id, is_video=is_video)
    except Exception as e:
        print(f"❌ [Navidrome 流元数据异常] ID={id}: {e}")
        return Response(status_code=503)

@router.get("/mv/{id}/meta")
async def nav_mv_meta(request: Request, id: str):
    try:
        real_id = re.sub(r'\D', '', str(id))
        if not real_id: return Response(status_code=404)
        return await handle_feishin_mv_meta(request, real_id)
    except Exception as e:
        print(f"❌ [Navidrome MV 元数据异常] ID={id}: {e}")
        return Response(status_code=503)

@router.post("/mv/license")
async def nav_mv_license(request: Request):
    try:
        return await handle_feishin_mv_license(request)
    except Exception as e:
        print(f"❌ [Navidrome MV License 异常]: {e}")
        return JSONResponse(status_code=503, content={"error": str(e)})

@router.get("/user")
async def nav_get_users(request: Request, _start: int = Query(0)):
    current_user = get_current_user(request)
    user_obj = {
        "id": current_user, 
        "username": current_user, 
        "name": current_user, 
        "isAdmin": True
    }
    return create_list_response([user_obj], 1, _start)

@router.get("/user/{id}")
async def nav_get_user_detail(id: str, request: Request):
    return {"id": id, "username": id, "name": id, "isAdmin": True}

def format_nav_playlist(pl: dict, current_user: str):
    if not pl: return {}
    
    pl_id_str = str(pl.get("id", ""))
    tracks = db.get_playlist_tracks(pl_id_str)
    cover_id = pl_id_str 
    total_size = 0
    
    if tracks:
        for track in tracks:
            total_size += refresh_playlist_track_metrics(dict(track)).get("size", 0)
        for track in reversed(tracks):
            cid = str(track.get("coverArt", "0"))
            if cid and cid != "0":
                cover_id = cid
                c_url = str(track.get("coverUrl") or "")
                if c_url.startswith("http"):
                    NAVIDROME_COVER_MAP[cid] = c_url
                    NAVIDROME_COVER_MAP[pl_id_str] = c_url
                break

    real_owner = pl.get("owner") or current_user

    c_time = pl.get("created", time.time())
    u_time = pl.get("updated", time.time())
    s_count = pl.get("song_count", 0)
    dur = pl.get("duration", 0)

    return {
        "id": pl_id_str,      
        "name": pl.get("name", "Unknown Playlist"),
        "comment": "",
        "owner": {"id": real_owner, "username": real_owner},
        "ownerName": real_owner,                             
        "ownerId": real_owner,    
        "isOwner": True,
        "editable": True,
        "allowedUser": True,
        "permission": {"canEdit": True, "canDelete": True, "canShare": True, "canDownload": True},
        "public": False,          
        "songCount": int(s_count),
        "duration": int(dur),
        "size": total_size,
        "created": time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(c_time)),
        "updatedAt": time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(u_time)),
        "coverArt": cover_id,
        "rules": "",
        "sync": False
    }

@router.get("/playlist")
async def nav_get_playlists_list(request: Request, _start: int = Query(0), _end: int = Query(100)):
    current_user = get_current_user(request)
    pls = db.get_playlists(current_user)
    formatted = [format_nav_playlist(p, current_user) for p in pls]
    
    end_idx = _end if _end > 0 else len(formatted)
    sliced = formatted[_start:end_idx]
    
    apply_starred_status(sliced, current_user)
    return create_list_response(sliced, len(formatted), _start)

@router.get("/playlist/{id}")
async def nav_get_playlist_detail(request: Request, id: str):
    current_user = get_current_user(request)
    pl = db.get_playlist(id, current_user)
    if not pl: return Response(status_code=404)
    return format_nav_playlist(pl, current_user)    
    

@router.get("/playlist/{id}/tracks")
async def nav_get_playlist_tracks(request: Request, id: str, _start: int = Query(0), _end: int = Query(100)):
    current_user = get_current_user(request)
    tracks = db.get_playlist_tracks(id)
    
    is_feishin = False
    ua = str(request.headers.get("user-agent", "")).lower()
    client_c = str(request.query_params.get("c", "")).lower()
    x_nd_client = str(request.headers.get("x-nd-client", "")).lower()
    if "feishin" in ua or "feishin" in client_c or "feishin" in x_nd_client:
        is_feishin = True

    formatted_tracks = []
    if tracks:
        for t in tracks:
            track_obj = refresh_playlist_track_metrics(dict(t))
            raw_artist = str(track_obj.get("artist") or "Unknown Artist")
            existing_artists = track_obj.get("artists") if isinstance(track_obj.get("artists"), list) else []
            if not existing_artists or (len(apple_api.split_artist_names(raw_artist)) > 1 and len(existing_artists) <= 1):
                rel_like = [
                    {"id": str(a.get("id", "")).replace("artist_", ""), "attributes": {"name": a.get("name", "")}}
                    for a in existing_artists
                    if isinstance(a, dict) and not str(a.get("id", "")).startswith("artist_name_")
                ]
                parsed_artists = apple_api.parse_artists(
                    raw_artist,
                    rel_like,
                    fallback_artist_id=track_obj.get("artistId") or track_obj.get("artist_id")
                )
            else:
                parsed_artists = [dict(a) for a in existing_artists]

            raw_album_artist = str(track_obj.get("albumArtist") or raw_artist)
            existing_album_artists = track_obj.get("albumArtists") if isinstance(track_obj.get("albumArtists"), list) else []
            if not existing_album_artists or (len(apple_api.split_artist_names(raw_album_artist)) > 1 and len(existing_album_artists) <= 1):
                if raw_album_artist == raw_artist:
                    parsed_album_artists = [dict(a) for a in parsed_artists]
                else:
                    rel_like_al = [
                        {"id": str(a.get("id", "")).replace("artist_", ""), "attributes": {"name": a.get("name", "")}}
                        for a in existing_album_artists
                        if isinstance(a, dict) and not str(a.get("id", "")).startswith("artist_name_")
                    ]
                    parsed_album_artists = apple_api.parse_artists(
                        raw_album_artist,
                        rel_like_al,
                        fallback_artist_id=track_obj.get("albumArtistId") or track_obj.get("album_artist_id")
                    )
            else:
                parsed_album_artists = [dict(a) for a in existing_album_artists]

            track_obj["displayArtist"] = raw_artist
            track_obj["displayAlbumArtist"] = raw_album_artist
            track_obj["artists"] = [dict(a) for a in parsed_artists]
            track_obj["albumArtists"] = [dict(a) for a in parsed_album_artists]
            track_obj["participants"] = {
                "albumartist": [dict(a) for a in parsed_album_artists],
                "artist": [dict(a) for a in parsed_artists]
            }
            if parsed_artists:
                track_obj["artistId"] = parsed_artists[0]["id"]
                track_obj["artist_id"] = parsed_artists[0]["id"]
            if parsed_album_artists:
                track_obj["albumArtistId"] = parsed_album_artists[0]["id"]
                track_obj["album_artist_id"] = parsed_album_artists[0]["id"]
            
            song_id = str(track_obj.get("id", ""))
            
            if song_id.startswith(("vido_", "video_", "mv_", "nmv_")):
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
            else:
                track_obj["path"] = f"https://music.apple.com/{apple_api.storefront}/song/{song_id}"
            track_obj["mediaFileId"] = song_id
            track_obj["songId"] = song_id
            track_obj["playlistId"] = str(id)
            track_obj["isOwner"] = True
            track_obj["editable"] = True
            track_obj["canEdit"] = True
            track_obj["canDelete"] = True
            track_obj["allowedUser"] = True
            track_obj["coverArt"] = song_id
            c_url = str(track_obj.get("coverUrl") or "")
            if c_url.startswith("http") and song_id:
                NAVIDROME_COVER_MAP[song_id] = c_url
            
            if not is_feishin:
                for k in ["composerId", "composer", "work", "grouping", "movementName", "movementNumber"]:
                    track_obj.pop(k, None)
                    
            formatted_tracks.append(track_obj)
            
    end_idx = _end if _end > 0 else len(formatted_tracks)
    sliced = formatted_tracks[_start:end_idx]

    missing_cover_ids = []
    seen_missing = set()
    for tr in sliced:
        sid = str(tr.get("id") or "")
        if sid and not sid.startswith(("vido_", "video_", "mv_", "nmv_")) and sid not in NAVIDROME_COVER_MAP:
            real_sid = re.sub(r'\D', '', sid)
            if real_sid and real_sid not in seen_missing:
                seen_missing.add(real_sid)
                missing_cover_ids.append(real_sid)

    if missing_cover_ids:
        async def _warm_covers(ids_list):
            chunks = [ids_list[i:i + 50] for i in range(0, len(ids_list), 50)]
            results = await asyncio.gather(*(apple_api.get_songs_by_ids(ch) for ch in chunks), return_exceptions=True)
            for batch in results:
                if not isinstance(batch, list):
                    continue
                for s in batch:
                    sid = str(s.get("id") or "")
                    if not sid:
                        continue
                    raw_url = (s.get("attributes") or {}).get("artwork", {}).get("url", "")
                    if not raw_url:
                        rels_al = (s.get("relationships") or {}).get("albums", {}).get("data") or []
                        if rels_al:
                            raw_url = (rels_al[0].get("attributes") or {}).get("artwork", {}).get("url", "")
                    pic_url = apple_api.format_artwork(raw_url)
                    if pic_url:
                        NAVIDROME_COVER_MAP[sid] = pic_url
        try:
            await asyncio.wait_for(_warm_covers(missing_cover_ids[:100]), timeout=2.5)
        except Exception:
            pass
        if len(missing_cover_ids) > 100:
            asyncio.create_task(_warm_covers(missing_cover_ids[100:]))

    await apple_api.enrich_artists_ids(sliced, wait_timeout=0.0)
    apply_starred_status(sliced, current_user)
    return create_list_response(sliced, len(formatted_tracks), _start)

@router.post("/playlist")
async def nav_create_playlist(request: Request):
    try: 
        payload = await request.json()
    except: 
        payload = {}
        
    name = payload.get("name") or request.query_params.get("name") or "New Playlist"
    current_user = get_current_user(request)
    
    pl_id = db.create_playlist(name, owner=current_user) 
    pl = db.get_playlist(pl_id)
    
    if not pl:
        return JSONResponse(status_code=500, content={"error": "Database creation failed"})
        
    return format_nav_playlist(pl, current_user)

@router.put("/playlist/{id}")
async def nav_update_playlist(request: Request, id: str):
    try: payload = await request.json()
    except: payload = {}
    
    current_user = get_current_user(request)
    if "name" in payload:
        db.update_playlist_name(id, payload["name"])
    return format_nav_playlist(db.get_playlist(id), current_user)

@router.delete("/playlist/{id}")
async def nav_delete_playlist(id: str):
    db.delete_playlist(id)
    return JSONResponse(content={}) 

@router.delete("/playlist/{id}/tracks")
async def nav_remove_track_from_playlist(request: Request, id: str):
    payload = {}
    try:
        payload = await request.json()
    except: pass 
        
    indexes = payload.get("indexes", [])
    
    target_song_id = request.query_params.get("id")
    if target_song_id:
        tracks = db.get_playlist_tracks(id)
        for idx, t in enumerate(tracks):
            if str(t.get("id")) == str(target_song_id):
                indexes.append(idx)
                break 
                
    if indexes:
        for idx in sorted(list(set(indexes)), reverse=True):
            db.remove_track_from_playlist(id, idx)
            
    return JSONResponse(content={})


@router.post("/playlist/{id}/tracks")
async def nav_add_tracks_to_playlist(request: Request, id: str):
    raw_body = await request.body()
    body_str = raw_body.decode('utf-8', errors='ignore')
    
    payload = {}
    song_ids = []
    album_ids = []

    if body_str:
        try:
            payload = json.loads(body_str)
            if isinstance(payload, dict):
                for key in ["ids", "songIds", "songId", "mediaFileIds", "itemIds", "trackIds", "tracks"]:
                    if payload.get(key):
                        song_ids = payload[key]
                        break
                if payload.get("albumIds"):
                    album_ids = payload["albumIds"]
            elif isinstance(payload, list):
                song_ids = payload
        except: pass

    if not song_ids:
        for key in ["id", "songId", "ids", "mediaFileId", "itemId"]:
            val = request.query_params.getlist(key)
            if val:
                song_ids = val
                break

    if isinstance(song_ids, str) or isinstance(song_ids, int):
        song_ids = [song_ids]
    if isinstance(album_ids, str) or isinstance(album_ids, int):
        album_ids = [album_ids]

    tracks_to_add = []

    if song_ids:
        raw_sids = [str(sid) for sid in song_ids if re.sub(r'\D', '', str(sid))]

        if raw_sids:
            try:
                async def fetch_and_map(raw_sid):
                    try:
                        real_sid = re.sub(r'\D', '', raw_sid)
                        if not real_sid:
                            return None
                        if raw_sid.startswith(("vido_", "video_", "mv_", "nmv_")):
                            mv_data = await apple_api.get_music_video_detail(real_sid)
                            if mv_data and mv_data.get("attributes"):
                                rels = mv_data.get("relationships", {})
                                mv_artist_id = ""
                                if rels.get("artists", {}).get("data"):
                                    mv_artist_id = str(rels["artists"]["data"][0].get("id", ""))
                                mv_album_id = f"virtual_mv_album_{mv_artist_id}" if mv_artist_id else "video_album_0"
                                video_obj = map_nav_video(mv_data, album_id=mv_album_id)
                                video_obj["id"] = raw_sid
                                video_obj["mediaFileId"] = raw_sid
                                video_obj["songId"] = raw_sid
                                return video_obj
                            return None
                        s_data = await apple_api.get_song_detail(real_sid)
                        if s_data and s_data.get("attributes"):
                            return map_nav_song(s_data, request=request)
                        return None
                    except Exception as e:
                        print(f"❌ [报错] 歌单获取曲目 {raw_sid} 失败: {type(e).__name__}: {e}")
                        return None

                tasks = [fetch_and_map(sid) for sid in raw_sids]
                results = await asyncio.gather(*tasks)
                tracks_to_add.extend([r for r in results if r])
                    
            except Exception as e:
                print(f"❌ [报错] 批量获取歌曲详情失败: {e}")

    if album_ids:
        for aid in album_ids:
            aid_str = str(aid)
            try:
                if aid_str.startswith("virtual_mv_album_") or aid_str.startswith("video_album_"):
                    real_artist_id = aid_str.replace("virtual_mv_album_", "").replace("video_album_", "")
                    display_artist = "Artist"
                    try:
                        art = await apple_api.get_artist_detail(real_artist_id)
                        display_artist = art.get("attributes", {}).get("name", "Artist")
                    except: pass
                    videos_raw = await apple_api.get_artist_music_videos(real_artist_id)
                    for idx, v in enumerate(videos_raw):
                        tracks_to_add.append(
                            map_nav_video(v, album_id=aid_str, force_artist_name=display_artist, force_artist_id=f"artist_{real_artist_id}", track_num=idx + 1)
                        )
                elif aid_str.startswith("apple_pl_"):
                    pl_id = aid_str[len("apple_pl_"):]
                    pl_data = await apple_api.get_apple_playlist_detail(pl_id)
                    pl_name = str((pl_data.get("attributes") or {}).get("name") or pl_id)
                    for idx, t in enumerate(pl_data.get("tracks") or []):
                        if not isinstance(t, dict) or not t.get("attributes"):
                            continue
                        if t.get("type") == "music-videos":
                            item = map_nav_video(t, album_id=aid_str, track_num=idx + 1)
                            item["album"] = pl_name
                            tracks_to_add.append(item)
                        else:
                            tracks_to_add.append(map_nav_song(t, default_album_id=aid_str, request=request))
                elif aid_str.startswith("virtual_mv_room_"):
                    room_item = await apple_api.get_mv_room_videos(aid_str[len("virtual_mv_room_"):])
                    room_name = str((room_item.get("attributes") or {}).get("name") or "★ Videos ★")
                    for idx, v in enumerate(room_item.get("videos") or []):
                        item = map_nav_video(v, album_id=aid_str, track_num=idx + 1)
                        item["album"] = room_name
                        tracks_to_add.append(item)
                elif aid_str.startswith("virtual_mv_genre_"):
                    curator_id = aid_str[len("virtual_mv_genre_"):]
                    content = await apple_api.get_genre_content(curator_id)
                    videos_raw = content.get("videos") or []
                    for idx, v in enumerate(videos_raw):
                        tracks_to_add.append(map_nav_video(v, album_id=aid_str, track_num=idx + 1))
                else:
                    real_album_id = re.sub(r'\D', '', aid_str.split("_ctx_")[0])
                    if real_album_id:
                        album_data = await apple_api.get_album_detail(real_album_id)
                        tracks_data = album_data.get("relationships", {}).get("tracks", {}).get("data", [])
                        album_is_atmos = is_atmos_traits(album_data.get("attributes", {}).get("audioTraits", []))
                        al_attr = album_data.get("attributes", {})
                        al_rels = album_data.get("relationships", {})
                        al_artist_name = al_attr.get("artistName") or "Unknown Artist"
                        al_artists_list = apple_api.parse_artists(
                            al_artist_name,
                            al_rels.get("artists", {}).get("data", []),
                            artist_url=al_attr.get("artistUrl", "")
                        )
                        for s in tracks_data:
                            tracks_to_add.append(
                                map_nav_song(
                                    s,
                                    default_album_id=aid_str,
                                    request=request,
                                    force_atmos=album_is_atmos,
                                    album_artists=al_artists_list,
                                    album_artist_name=al_artist_name
                                )
                            )
            except Exception as e:
                print(f"❌ [报错] 获取专辑 {aid_str} 曲目失败: {type(e).__name__}: {e}")

    if tracks_to_add:
        await apple_api.enrich_artists_ids(tracks_to_add, wait_timeout=1.5)
        db.add_tracks_to_playlist(id, tracks_to_add)
        print(f"✅ [成功] 批量写入，向歌单增加了 {len(tracks_to_add)} 首歌曲！")
    elif song_ids or album_ids:
        print(f"⚠️ [警告] 添加歌单曲目为空，未写入任何数据: song_ids={song_ids}, album_ids={album_ids}")

    return Response(status_code=200)

@router.get("/video.html")
async def serve_video_html():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    mv_html = os.path.join(base_dir, "mv", "video.html")
    if os.path.exists(mv_html):
        return FileResponse(mv_html)
    return Response(status_code=404)

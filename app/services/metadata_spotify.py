from __future__ import annotations

import base64
from typing import List, Optional, Tuple
import httpx

from app.models import ArtistBinding, PlatformRelease, TrackMeta


async def _get_spotify_token(
    client: httpx.AsyncClient, client_id: str, client_secret: str
) -> Optional[str]:
    if not client_id or not client_secret:
        return None
    auth = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
    resp = await client.post(
        "https://accounts.spotify.com/api/token",
        headers={"Authorization": f"Basic {auth}"},
        data={"grant_type": "client_credentials"},
        timeout=12.0,
    )
    if resp.status_code != 200:
        return None
    return resp.json().get("access_token")


async def search_spotify(
    album: str,
    artist: str = "",
    client_id: str = "",
    client_secret: str = "",
    max_results: int = 2,
) -> Tuple[List[PlatformRelease], Optional[str]]:
    if not client_id or not client_secret:
        return [], None

    results: List[PlatformRelease] = []
    try:
        async with httpx.AsyncClient(follow_redirects=True) as client:
            token = await _get_spotify_token(client, client_id, client_secret)
            if not token:
                return [], "Spotify Token 获取失败，请检查 Client ID / Secret。"

            headers = {"Authorization": f"Bearer {token}"}
            q = f'album:"{album}"' + (f' artist:"{artist}"' if artist else "")
            resp = await client.get(
                "https://api.spotify.com/v1/search",
                params={"q": q, "type": "album", "limit": 5},
                headers=headers,
                timeout=15.0,
            )
            if resp.status_code != 200:
                return [], f"Spotify 搜索失败 (HTTP {resp.status_code})"

            items = (resp.json().get("albums") or {}).get("items") or []
            for it in items[:max_results]:
                aid = it.get("id")
                if not aid:
                    continue
                d_resp = await client.get(
                    f"https://api.spotify.com/v1/albums/{aid}",
                    headers=headers,
                    timeout=15.0,
                )
                if d_resp.status_code != 200:
                    continue
                data = d_resp.json()

                artists = [a.get("name", "").strip() for a in (data.get("artists") or []) if a.get("name")]
                is_va = any(a.lower() in ("various", "various artists") for a in artists)
                if is_va:
                    artists = ["Various Artists"]

                raw_type = (data.get("album_type") or "album").lower()
                if raw_type == "compilation":
                    rel_type = "合集" if is_va else "精选集"
                elif raw_type == "single":
                    total_tracks = int(data.get("total_tracks") or 1)
                    rel_type = "EP" if total_tracks >= 3 else "单曲"
                else:
                    rel_type = "专辑"

                images = data.get("images") or []
                cover_url = images[0].get("url") if images else None

                tracks: List[TrackMeta] = []
                for trk in (data.get("tracks") or {}).get("items") or []:
                    t_artists = [
                        ArtistBinding(name=a.get("name", "").strip())
                        for a in (trk.get("artists") or [])
                        if a.get("name")
                    ]
                    dur_ms = trk.get("duration_ms")
                    tracks.append(
                        TrackMeta(
                            disc=int(trk.get("disc_number") or 1),
                            track_number=int(trk.get("track_number") or len(tracks) + 1),
                            title=(trk.get("name") or "").strip(),
                            duration_sec=int(round(dur_ms / 1000)) if dur_ms else None,
                            artists=t_artists,
                        )
                    )

                results.append(
                    PlatformRelease(
                        platform="Spotify",
                        platform_id=aid,
                        url=(data.get("external_urls") or {}).get("spotify")
                        or f"https://open.spotify.com/album/{aid}",
                        title=(data.get("name") or "").strip(),
                        artists=artists,
                        release_date=(data.get("release_date") or "").strip(),
                        label=(data.get("label") or "").strip(),
                        release_type=rel_type,
                        raw_type=raw_type,
                        is_various_artists=is_va,
                        edition_note=f"Spotify · {data.get('release_date', '')}",
                        tracks=tracks,
                        cover_url=cover_url,
                    )
                )
    except Exception as e:
        return results, f"Spotify 查询异常: {e}"

    return results, None

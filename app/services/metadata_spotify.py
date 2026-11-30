from __future__ import annotations

import base64
import html as html_lib
import re
from typing import List, Optional, Tuple
import httpx
from bs4 import BeautifulSoup

from app.config import build_http_client
from app.models import ArtistBinding, PlatformRelease, TrackMeta

WEB_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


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


def _parse_spotify_api_album(data: dict, aid: str) -> PlatformRelease:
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

    return PlatformRelease(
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


async def search_spotify(
    album: str,
    artist: str = "",
    client_id: str = "",
    client_secret: str = "",
    max_results: int = 2,
    proxy_url: str = "",
) -> Tuple[List[PlatformRelease], Optional[str]]:
    if not client_id or not client_secret:
        return [], None

    results: List[PlatformRelease] = []
    try:
        async with build_http_client(proxy_url=proxy_url) as client:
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
                results.append(_parse_spotify_api_album(d_resp.json(), aid))
    except Exception as e:
        return results, f"Spotify 查询异常: {e}"

    return results, None


async def fetch_spotify_by_url(
    url: str,
    client_id: str = "",
    client_secret: str = "",
    proxy_url: str = "",
) -> Tuple[Optional[PlatformRelease], Optional[str]]:
    m = re.search(r"open\.spotify\.com/(?:intl-[a-z-]+/)?album/([A-Za-z0-9]+)", url, re.IGNORECASE)
    if not m:
        return None, "无法识别 Spotify 专辑链接，请粘贴 open.spotify.com/album/... 地址"
    aid = m.group(1)
    canonical_url = f"https://open.spotify.com/album/{aid}"

    try:
        async with build_http_client(proxy_url=proxy_url) as client:
            # 1. Prefer official Spotify API if credentials are configured
            if client_id and client_secret:
                token = await _get_spotify_token(client, client_id, client_secret)
                if token:
                    d_resp = await client.get(
                        f"https://api.spotify.com/v1/albums/{aid}",
                        headers={"Authorization": f"Bearer {token}"},
                        timeout=15.0,
                    )
                    if d_resp.status_code == 200:
                        rel = _parse_spotify_api_album(d_resp.json(), aid)
                        rel.edition_note = f"直链解析 · {rel.edition_note}"
                        return rel, None

            # 2. Public webpage OpenGraph fallback (works without Spotify API key!)
            resp = await client.get(canonical_url, headers=WEB_HEADERS, timeout=15.0)
            if resp.status_code != 200:
                return None, f"访问 Spotify 专辑页失败 (HTTP {resp.status_code})"

            soup = BeautifulSoup(resp.text, "html.parser")
            def _meta(prop: str) -> str:
                tag = soup.find("meta", attrs={"property": prop}) or soup.find("meta", attrs={"name": prop})
                return html_lib.unescape(tag.get("content", "")).strip() if tag and tag.get("content") else ""

            title = _meta("og:title")
            desc = _meta("og:description")
            cover_url = _meta("og:image") or None
            rel_date = _meta("music:release_date")
            if rel_date and len(rel_date) >= 10:
                rel_date = rel_date[:10]

            # og:description format is usually: "Artist · Album · 2026 · 10 songs."
            artists: List[str] = []
            rel_type = "专辑"
            if desc:
                parts = [p.strip() for p in desc.split("·")]
                if parts:
                    artists = [parts[0]]
                if len(parts) >= 2:
                    t_low = parts[1].lower()
                    if "ep" in t_low:
                        rel_type = "EP"
                    elif "single" in t_low:
                        rel_type = "单曲"
                    elif "compilation" in t_low:
                        rel_type = "精选集"
                if not rel_date and len(parts) >= 3:
                    m_y = re.search(r"(\d{4})", parts[2])
                    if m_y:
                        rel_date = m_y.group(1)

            is_va = any(a.lower() in ("various", "various artists") for a in artists)
            if is_va:
                artists = ["Various Artists"]
                if rel_type == "精选集":
                    rel_type = "合集"

            if not title:
                return None, "未能从 Spotify 页面提取专辑信息（建议在设置中配置 Spotify API 以获取完整曲目列表）"

            return (
                PlatformRelease(
                    platform="Spotify",
                    platform_id=aid,
                    url=canonical_url,
                    title=title,
                    artists=artists,
                    release_date=rel_date,
                    label="",
                    release_type=rel_type,
                    raw_type="Spotify Web",
                    is_various_artists=is_va,
                    edition_note=f"Spotify 网页直链（配 API 可抓完整曲目）",
                    tracks=[],
                    cover_url=cover_url,
                ),
                None,
            )
    except Exception as e:
        return None, f"解析 Spotify 链接异常: {e}"

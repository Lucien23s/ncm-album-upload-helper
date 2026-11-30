from __future__ import annotations

import json
import re
from datetime import datetime
from typing import List, Optional, Tuple
from urllib.parse import quote_plus
import httpx
from bs4 import BeautifulSoup

from app.models import ArtistBinding, PlatformRelease, TrackMeta

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


def _parse_iso_duration(dur: str) -> Optional[int]:
    if not dur:
        return None
    # e.g. P00H04M32S or PT4M32S
    m = re.search(r"(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", dur)
    if not m:
        return None
    h = int(m.group(1) or 0)
    mi = int(m.group(2) or 0)
    s = int(m.group(3) or 0)
    total = h * 3600 + mi * 60 + s
    return total if total > 0 else None


def _parse_bandcamp_date(raw: str) -> str:
    if not raw:
        return ""
    raw = raw.strip()
    # e.g. "05 Nov 2021 00:00:00 GMT" or "2021-11-05"
    m_iso = re.match(r"^(\d{4}-\d{2}-\d{2})", raw)
    if m_iso:
        return m_iso.group(1)
    for fmt in ("%d %b %Y %H:%M:%S %Z", "%d %b %Y", "%B %d, %Y"):
        try:
            dt = datetime.strptime(raw, fmt)
            return dt.strftime("%Y-%m-%d")
        except Exception:
            continue
    m_y = re.search(r"(\d{4})", raw)
    return m_y.group(1) if m_y else ""


async def _parse_bandcamp_album(
    client: httpx.AsyncClient, url: str
) -> Optional[PlatformRelease]:
    resp = await client.get(url, headers=HEADERS, timeout=15.0)
    if resp.status_code != 200:
        return None
    soup = BeautifulSoup(resp.text, "html.parser")
    ld_tag = soup.find("script", attrs={"type": "application/ld+json"})
    if not ld_tag or not ld_tag.string:
        return None
    try:
        ld = json.loads(ld_tag.string)
    except Exception:
        return None

    title = (ld.get("name") or "").strip()
    if not title:
        return None

    by_artist = ld.get("byArtist") or {}
    artist_name = (by_artist.get("name") or "").strip()
    artists = [artist_name] if artist_name else []
    is_va = any(a.lower() in ("various", "various artists") for a in artists)
    if is_va:
        artists = ["Various Artists"]

    publisher = ld.get("publisher") or {}
    label_name = (publisher.get("name") or "").strip()

    rel_date = _parse_bandcamp_date(ld.get("datePublished") or "")
    description = (ld.get("description") or "").strip()
    cover_url = ld.get("image")
    if isinstance(cover_url, list) and cover_url:
        cover_url = cover_url[0]
    # Upgrade bandcamp cover to full original resolution (_0.jpg or _10.jpg)
    if isinstance(cover_url, str):
        cover_url = re.sub(r"_\d+(\.\w+)$", r"_10\1", cover_url)

    tracks: List[TrackMeta] = []
    track_block = ld.get("track") or {}
    for idx, item in enumerate(track_block.get("itemListElement") or [], start=1):
        t_obj = item.get("item") or {}
        t_name = (t_obj.get("name") or "").strip()
        pos = item.get("position") or idx
        # For VA albums on Bandcamp, track name is often "Artist - Title"
        t_artists: List[ArtistBinding] = []
        if is_va and " - " in t_name:
            parts = t_name.split(" - ", 1)
            t_artists = [ArtistBinding(name=parts[0].strip())]
            t_name = parts[1].strip()
        tracks.append(
            TrackMeta(
                disc=1,
                track_number=int(pos),
                title=t_name,
                duration_sec=_parse_iso_duration(t_obj.get("duration") or ""),
                artists=t_artists,
            )
        )

    # Infer type roughly by track count / title keywords
    lower_t = title.lower()
    if "demo" in lower_t:
        rel_type, raw_type = "Demo", "Demo"
    elif "compilation" in lower_t or is_va:
        rel_type, raw_type = ("合集" if is_va else "精选集"), "Compilation"
    elif re.search(r"\bep\b", lower_t) or (2 <= len(tracks) <= 5):
        rel_type, raw_type = "EP", "EP"
    elif len(tracks) == 1:
        rel_type, raw_type = "单曲", "Single"
    else:
        rel_type, raw_type = "专辑", "Album"

    return PlatformRelease(
        platform="Bandcamp",
        platform_id=url,
        url=url,
        title=title,
        artists=artists,
        release_date=rel_date,
        label=label_name,
        release_type=rel_type,
        raw_type=raw_type,
        is_various_artists=is_va,
        edition_note="Bandcamp 数字版",
        description=description,
        tracks=tracks,
        cover_url=cover_url if isinstance(cover_url, str) else None,
    )


def _clean_bandcamp_url(raw_url: str) -> str:
    url = (raw_url or "").split("?")[0].strip()
    # Bandcamp autocomplete sometimes duplicates the scheme+host prefix:
    # e.g. "https://artist.bandcamp.comhttps://artist.bandcamp.com/album/foo"
    last_http = max(url.rfind("https://"), url.rfind("http://"))
    if last_http > 0:
        url = url[last_http:]
    return url


async def search_bandcamp(
    album: str,
    artist: str = "",
    max_results: int = 2,
) -> Tuple[List[PlatformRelease], Optional[str]]:
    queries = [f"{artist} {album}".strip()]
    if artist and album:
        queries.append(album.strip())

    results: List[PlatformRelease] = []

    try:
        async with httpx.AsyncClient(follow_redirects=True) as client:
            album_urls: List[str] = []
            last_status = 200
            for q in queries:
                if not q:
                    continue
                resp = await client.get(
                    "https://bandcamp.com/api/fuzzysearch/2/app_autocomplete",
                    params={"q": q, "param_with_locations": "true"},
                    headers=HEADERS,
                    timeout=15.0,
                )
                last_status = resp.status_code
                if resp.status_code != 200:
                    continue
                data = resp.json()
                for item in data.get("results") or []:
                    if item.get("type") != "a":
                        continue
                    href = _clean_bandcamp_url(item.get("url") or "")
                    if "/album/" in href and href not in album_urls:
                        album_urls.append(href)
                    if len(album_urls) >= max_results:
                        break
                if album_urls:
                    break

            if not album_urls and last_status != 200:
                return [], f"Bandcamp 搜索失败 (HTTP {last_status})"

            for u in album_urls[:max_results]:
                parsed = await _parse_bandcamp_album(client, u)
                if parsed:
                    results.append(parsed)
    except Exception as e:
        return results, f"Bandcamp 查询异常: {e}"

    return results, None

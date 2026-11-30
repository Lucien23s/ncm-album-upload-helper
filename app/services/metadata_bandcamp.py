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


API_HEADERS = {
    **HEADERS,
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://bandcamp.com/",
    "Origin": "https://bandcamp.com",
}


def _clean_bandcamp_url(raw_url: str) -> str:
    url = (raw_url or "").split("?")[0].strip()
    # Bandcamp autocomplete sometimes duplicates the scheme+host prefix:
    # e.g. "https://artist.bandcamp.comhttps://artist.bandcamp.com/album/foo"
    last_http = max(url.rfind("https://"), url.rfind("http://"))
    if last_http > 0:
        url = url[last_http:]
    return url


def _safe_json(resp: httpx.Response) -> Optional[dict]:
    if resp.status_code != 200:
        return None
    text = (resp.text or "").strip()
    if not text.startswith("{"):
        return None
    try:
        return json.loads(text)
    except Exception:
        return None


async def _find_bandcamp_album_urls(
    client: httpx.AsyncClient, q: str, max_results: int
) -> Tuple[List[str], List[str]]:
    album_urls: List[str] = []
    diag: List[str] = []

    # Primary: Bandcamp public elastic autocomplete API (POST)
    try:
        r1 = await client.post(
            "https://bandcamp.com/api/bcsearch_public_api/1/autocomplete_elastic",
            json={
                "search_text": q,
                "search_filter": "a",
                "full_page": False,
                "fan_id": None,
            },
            headers=API_HEADERS,
            timeout=15.0,
        )
        d1 = _safe_json(r1)
        if d1:
            items = ((d1.get("auto") or {}).get("results")) or d1.get("results") or []
            for item in items:
                if item.get("type") != "a":
                    continue
                raw_u = item.get("item_url_path") or item.get("url") or ""
                if raw_u.startswith("/") and item.get("item_url_root"):
                    raw_u = item["item_url_root"].rstrip("/") + raw_u
                href = _clean_bandcamp_url(raw_u)
                if "/album/" in href and href not in album_urls:
                    album_urls.append(href)
                if len(album_urls) >= max_results:
                    return album_urls, diag
        else:
            diag.append(f"elastic HTTP {r1.status_code} (非JSON)")
    except Exception as e:
        diag.append(f"elastic 异常: {type(e).__name__}")

    # Fallback: Bandcamp fuzzysearch autocomplete API (GET)
    try:
        r2 = await client.get(
            "https://bandcamp.com/api/fuzzysearch/2/app_autocomplete",
            params={"q": q, "param_with_locations": "true"},
            headers=API_HEADERS,
            timeout=15.0,
        )
        d2 = _safe_json(r2)
        if d2:
            for item in d2.get("results") or []:
                if item.get("type") != "a":
                    continue
                href = _clean_bandcamp_url(item.get("url") or "")
                if "/album/" in href and href not in album_urls:
                    album_urls.append(href)
                if len(album_urls) >= max_results:
                    return album_urls, diag
        else:
            diag.append(f"fuzzy HTTP {r2.status_code} (非JSON)")
    except Exception as e:
        diag.append(f"fuzzy 异常: {type(e).__name__}")

    return album_urls, diag


async def search_bandcamp(
    album: str,
    artist: str = "",
    max_results: int = 2,
) -> Tuple[List[PlatformRelease], Optional[str]]:
    queries = [f"{artist} {album}".strip()]
    if artist and album:
        queries.append(album.strip())

    results: List[PlatformRelease] = []
    all_diags: List[str] = []

    try:
        async with httpx.AsyncClient(follow_redirects=True) as client:
            album_urls: List[str] = []
            for q in queries:
                if not q:
                    continue
                album_urls, diag = await _find_bandcamp_album_urls(client, q, max_results)
                all_diags.extend(diag)
                if album_urls:
                    break

            for u in album_urls[:max_results]:
                parsed = await _parse_bandcamp_album(client, u)
                if parsed:
                    results.append(parsed)
    except Exception as e:
        return results, f"Bandcamp 查询异常: {e}"

    if not results and all_diags:
        return [], (
            f"Bandcamp 搜索接口当前对你的网络返回了验证页（{'; '.join(all_diags[:2])}），"
            "可点击下方「解析 Bandcamp 直链」粘贴专辑网址直接抓，或切换代理节点重试"
        )
    return results, None


async def fetch_bandcamp_by_url(
    url: str,
) -> Tuple[Optional[PlatformRelease], Optional[str]]:
    clean_url = _clean_bandcamp_url(url)
    if not clean_url or "bandcamp.com" not in clean_url:
        return None, "请输入有效的 Bandcamp 专辑链接（包含 bandcamp.com/album/...）"
    try:
        async with httpx.AsyncClient(follow_redirects=True) as client:
            parsed = await _parse_bandcamp_album(client, clean_url)
            if parsed:
                return parsed, None
            return None, "未能从该 Bandcamp 页面解析到专辑信息（页面可能返回了验证页或链接不是专辑页）"
    except Exception as e:
        return None, f"解析 Bandcamp 链接异常: {e}"

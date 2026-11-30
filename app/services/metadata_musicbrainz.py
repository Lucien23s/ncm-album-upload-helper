from __future__ import annotations

import asyncio
import re
from typing import List, Optional, Tuple
import httpx

from app.config import build_http_client
from app.models import ArtistBinding, PlatformRelease, TrackMeta

MB_HEADERS = {
    "User-Agent": "NCMAlbumHelper/1.0 (https://github.com/Lucien23s/ncm-album-upload-helper)",
    "Accept": "application/json",
}


async def _mb_get(
    client: httpx.AsyncClient, url: str, params: dict, max_retries: int = 2
) -> httpx.Response:
    resp = None
    for attempt in range(max_retries + 1):
        resp = await client.get(url, params=params, headers=MB_HEADERS, timeout=15.0)
        if resp.status_code not in (429, 503):
            return resp
        if attempt < max_retries:
            await asyncio.sleep(1.2 * (attempt + 1))

    # If shared proxy IP hit MusicBrainz 503/429 rate limit, try direct connection once
    if resp is not None and resp.status_code in (429, 503):
        try:
            async with httpx.AsyncClient(follow_redirects=True, trust_env=False) as direct:
                d_resp = await direct.get(url, params=params, headers=MB_HEADERS, timeout=12.0)
                if d_resp.status_code == 200:
                    return d_resp
        except Exception:
            pass
    return resp


def _map_mb_type(primary: str, secondary: List[str], is_va: bool) -> Tuple[str, str]:
    sec_lower = {s.lower() for s in (secondary or [])}
    p_lower = (primary or "").lower()
    raw = " / ".join([primary] + list(secondary or [])) if primary else ""

    if "demo" in sec_lower:
        return "Demo", raw or "Demo"
    if "compilation" in sec_lower:
        return ("合集" if is_va else "精选集"), raw or "Compilation"
    if p_lower == "ep":
        return "EP", raw or "EP"
    if p_lower == "single":
        return "单曲", raw or "Single"
    return "专辑", raw or "Album"


async def _fetch_mb_release_detail(
    client: httpx.AsyncClient, mbid: str
) -> Optional[PlatformRelease]:
    d_resp = await _mb_get(
        client,
        f"https://musicbrainz.org/ws/2/release/{mbid}",
        params={
            "inc": "recordings+artist-credits+labels+release-groups",
            "fmt": "json",
        },
    )
    if d_resp.status_code != 200:
        return None
    detail = d_resp.json()

    ac = detail.get("artist-credit") or []
    artists = [
        (a.get("name") or (a.get("artist") or {}).get("name") or "").strip()
        for a in ac
        if isinstance(a, dict)
    ]
    artists = [a for a in artists if a]
    is_va = any(a.lower() in ("various", "various artists") for a in artists)
    if is_va:
        artists = ["Various Artists"]

    rg = detail.get("release-group") or {}
    rel_type, raw_type = _map_mb_type(
        rg.get("primary-type") or "",
        rg.get("secondary-types") or [],
        is_va,
    )

    label_info = detail.get("label-info") or []
    label_name = ""
    if label_info and isinstance(label_info[0], dict):
        lbl = label_info[0].get("label") or {}
        label_name = (lbl.get("name") or "").strip()

    tracks: List[TrackMeta] = []
    for disc_idx, medium in enumerate(detail.get("media") or [], start=1):
        for t_idx, trk in enumerate(medium.get("tracks") or [], start=1):
            rec = trk.get("recording") or {}
            dur_ms = trk.get("length") or rec.get("length")
            dur_sec = int(round(dur_ms / 1000)) if dur_ms else None
            t_ac = trk.get("artist-credit") or rec.get("artist-credit") or []
            t_artists = [
                ArtistBinding(
                    name=(
                        a.get("name") or (a.get("artist") or {}).get("name") or ""
                    ).strip()
                )
                for a in t_ac
                if isinstance(a, dict)
                and (a.get("name") or (a.get("artist") or {}).get("name"))
            ]
            tracks.append(
                TrackMeta(
                    disc=disc_idx,
                    track_number=int(trk.get("position") or t_idx),
                    title=(trk.get("title") or rec.get("title") or "").strip(),
                    duration_sec=dur_sec,
                    artists=t_artists,
                )
            )

    cover_url = None
    caa_url = f"https://coverartarchive.org/release/{mbid}/front"
    try:
        c_resp = await client.head(caa_url, headers=MB_HEADERS, timeout=6.0)
        if c_resp.status_code in (200, 302, 307):
            cover_url = str(c_resp.url)
    except Exception:
        pass

    country = detail.get("country") or ""
    rel_date = (detail.get("date") or "").strip()
    note = " · ".join([p for p in [country, rel_date] if p])

    return PlatformRelease(
        platform="MusicBrainz",
        platform_id=mbid,
        url=f"https://musicbrainz.org/release/{mbid}",
        title=(detail.get("title") or "").strip(),
        artists=artists,
        release_date=rel_date,
        label=label_name,
        release_type=rel_type,
        raw_type=raw_type,
        is_various_artists=is_va,
        edition_note=note,
        tracks=tracks,
        cover_url=cover_url,
    )


async def search_musicbrainz(
    album: str,
    artist: str = "",
    max_results: int = 2,
    proxy_url: str = "",
) -> Tuple[List[PlatformRelease], Optional[str]]:
    query_parts = [f'release:"{album}"']
    if artist:
        query_parts.append(f'artist:"{artist}"')
    query = " AND ".join(query_parts)

    results: List[PlatformRelease] = []
    try:
        async with build_http_client(proxy_url=proxy_url) as client:
            resp = await _mb_get(
                client,
                "https://musicbrainz.org/ws/2/release/",
                params={"query": query, "fmt": "json", "limit": 6},
            )
            if resp.status_code != 200:
                return [], f"MusicBrainz 搜索失败 (HTTP {resp.status_code}，可能触发限流或服务繁忙)"

            releases = resp.json().get("releases") or []
            releases.sort(key=lambda r: r.get("date") or "9999-99-99")

            for rel in releases[:max_results]:
                mbid = rel.get("id")
                if not mbid:
                    continue
                await asyncio.sleep(1.05)
                parsed = await _fetch_mb_release_detail(client, mbid)
                if parsed:
                    results.append(parsed)
    except Exception as e:
        return results, f"MusicBrainz 查询异常: {e}"

    return results, None


async def fetch_musicbrainz_by_url(
    url: str,
    proxy_url: str = "",
) -> Tuple[Optional[PlatformRelease], Optional[str]]:
    m_rel = re.search(r"musicbrainz\.org/release/([0-9a-f-]{36})", url, re.IGNORECASE)
    m_rg = re.search(r"musicbrainz\.org/release-group/([0-9a-f-]{36})", url, re.IGNORECASE)
    if not m_rel and not m_rg:
        return None, "无法识别 MusicBrainz 链接，请粘贴包含 /release/UUID 或 /release-group/UUID 的地址"

    try:
        async with build_http_client(proxy_url=proxy_url) as client:
            mbid = m_rel.group(1) if m_rel else None
            if not mbid and m_rg:
                rg_resp = await _mb_get(
                    client,
                    f"https://musicbrainz.org/ws/2/release-group/{m_rg.group(1)}",
                    params={"inc": "releases", "fmt": "json"},
                )
                if rg_resp.status_code != 200:
                    return None, f"获取 MusicBrainz Release Group 失败 (HTTP {rg_resp.status_code})"
                rels = rg_resp.json().get("releases") or []
                rels.sort(key=lambda r: r.get("date") or "9999-99-99")
                if not rels:
                    return None, "该 MusicBrainz Release Group 下未找到发行版本"
                mbid = rels[0].get("id")
                await asyncio.sleep(1.05)

            parsed = await _fetch_mb_release_detail(client, mbid)
            if parsed:
                parsed.edition_note = f"直链解析 · {parsed.edition_note}".strip(" ·")
                return parsed, None
            return None, "无法获取该 MusicBrainz 专辑详情（可能触发 503 限流，请稍后重试）"
    except Exception as e:
        return None, f"解析 MusicBrainz 链接异常: {e}"

from __future__ import annotations

import asyncio
from typing import List
import httpx

from app.models import NcmArtistCandidate

NCM_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Referer": "https://music.163.com/",
    "Cookie": "appver=2.0.2",
}


async def _fetch_artist_detail_works(client: httpx.AsyncClient, artist_id: str) -> List[str]:
    try:
        resp = await client.get(
            f"https://music.163.com/api/v1/artist/{artist_id}",
            headers=NCM_HEADERS,
            timeout=8.0,
        )
        if resp.status_code != 200:
            return []
        data = resp.json()
        hot_songs = data.get("hotSongs") or []
        return [s.get("name", "").strip() for s in hot_songs[:3] if s.get("name")]
    except Exception:
        return []


async def search_ncm_artists(query: str, limit: int = 30) -> List[NcmArtistCandidate]:
    q = (query or "").strip()
    if not q:
        return []

    candidates: List[NcmArtistCandidate] = []
    async with httpx.AsyncClient(follow_redirects=True) as client:
        # If query is pure numeric artist ID, fetch directly
        if q.isdigit():
            try:
                resp = await client.get(
                    f"https://music.163.com/api/v1/artist/{q}",
                    headers=NCM_HEADERS,
                    timeout=10.0,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    art = data.get("artist") or {}
                    if art.get("id"):
                        works = [
                            s.get("name", "").strip()
                            for s in (data.get("hotSongs") or [])[:4]
                            if s.get("name")
                        ]
                        candidates.append(
                            NcmArtistCandidate(
                                id=str(art["id"]),
                                name=art.get("name", ""),
                                alias=art.get("alias") or [],
                                avatar=art.get("img1v1Url") or art.get("picUrl"),
                                album_size=int(art.get("albumSize") or 0),
                                music_size=int(art.get("musicSize") or 0),
                                sample_works=works,
                                url=f"https://music.163.com/#/artist?id={art['id']}",
                            )
                        )
                        return candidates
            except Exception:
                pass

        # Search by keyword: fetch 2 pages (top 100) concurrently so exact matches
        # that aren't in NCM's top-10 popularity ranking are still surfaced!
        try:
            async def _fetch_page(offset: int) -> list:
                for endpoint in (
                    "https://music.163.com/api/cloudsearch/pc",
                    "https://music.163.com/api/search/get",
                ):
                    try:
                        resp = await client.post(
                            endpoint,
                            data={"s": q, "type": "100", "offset": str(offset), "limit": "50"},
                            headers=NCM_HEADERS,
                            timeout=12.0,
                        )
                        if resp.status_code == 200:
                            arts = (resp.json().get("result") or {}).get("artists") or []
                            if arts:
                                return arts
                    except Exception:
                        continue
                return []

            pages = await asyncio.gather(_fetch_page(0), _fetch_page(50))
            raw_artists = []
            seen_ids = set()
            for page_list in pages:
                for art in page_list:
                    aid = str(art.get("id") or "")
                    if not aid or aid in seen_ids:
                        continue
                    seen_ids.add(aid)
                    raw_artists.append(art)

            q_lower = q.lower()

            def _rank_key(item_with_idx):
                orig_idx, art = item_with_idx
                name = (art.get("name") or "").strip().lower()
                aliases = [str(a).strip().lower() for a in (art.get("alias") or [])]
                albums = int(art.get("albumSize") or 0)
                if name == q_lower:
                    return (0, -albums, orig_idx)
                if q_lower in aliases:
                    return (1, -albums, orig_idx)
                if name.startswith(q_lower):
                    return (2, orig_idx, -albums)
                return (3, orig_idx, -albums)

            ranked = [art for _, art in sorted(enumerate(raw_artists), key=_rank_key)]

            for art in ranked[:limit]:
                aid = str(art.get("id") or "")
                candidates.append(
                    NcmArtistCandidate(
                        id=aid,
                        name=art.get("name", ""),
                        alias=art.get("alias") or [],
                        avatar=art.get("img1v1Url") or art.get("picUrl"),
                        album_size=int(art.get("albumSize") or 0),
                        music_size=int(art.get("musicSize") or 0),
                        sample_works=[],
                        url=f"https://music.163.com/#/artist?id={aid}",
                    )
                )

            # Enrich top 8 candidates with sample works concurrently
            if candidates:
                top_tasks = [
                    _fetch_artist_detail_works(client, c.id) for c in candidates[:8]
                ]
                works_list = await asyncio.gather(*top_tasks, return_exceptions=True)
                for c, w in zip(candidates[:8], works_list):
                    if isinstance(w, list):
                        c.sample_works = w
        except Exception:
            return candidates

    return candidates

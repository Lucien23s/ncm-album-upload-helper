from __future__ import annotations

import asyncio
import math
from typing import List, Tuple
import httpx

from app.models import NcmArtistCandidate, NcmArtistSearchResponse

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
            timeout=5.0,
        )
        if resp.status_code != 200:
            return []
        data = resp.json()
        hot_songs = data.get("hotSongs") or []
        return [s.get("name", "").strip() for s in hot_songs[:3] if s.get("name")]
    except Exception:
        return []


async def _fetch_ncm_page(
    client: httpx.AsyncClient, query: str, offset: int, limit: int
) -> Tuple[list, int]:
    for endpoint in (
        "https://music.163.com/api/cloudsearch/pc",
        "https://music.163.com/api/search/get",
    ):
        try:
            resp = await client.post(
                endpoint,
                data={
                    "s": query,
                    "type": "100",
                    "offset": str(offset),
                    "limit": str(limit),
                },
                headers=NCM_HEADERS,
                timeout=12.0,
            )
            if resp.status_code == 200:
                res = resp.json().get("result") or {}
                arts = res.get("artists") or []
                total = int(res.get("artistCount") or len(arts))
                if arts or total == 0:
                    return arts, total
        except Exception:
            continue
    return [], 0


def _to_candidate(art: dict) -> NcmArtistCandidate:
    aid = str(art.get("id") or "")
    return NcmArtistCandidate(
        id=aid,
        name=art.get("name", ""),
        alias=art.get("alias") or [],
        avatar=art.get("img1v1Url") or art.get("picUrl"),
        album_size=int(art.get("albumSize") or 0),
        music_size=int(art.get("musicSize") or 0),
        sample_works=[],
        url=f"https://music.163.com/#/artist?id={aid}",
    )


async def search_ncm_artists(
    query: str, page: int = 1, page_size: int = 20
) -> NcmArtistSearchResponse:
    q = (query or "").strip()
    page = max(1, int(page or 1))
    page_size = max(5, min(50, int(page_size or 20)))
    if not q:
        return NcmArtistSearchResponse(items=[], total=0, page=1, page_size=page_size, total_pages=1)

    candidates: List[NcmArtistCandidate] = []
    total = 0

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
                        return NcmArtistSearchResponse(
                            items=candidates, total=1, page=1, page_size=page_size, total_pages=1
                        )
            except Exception:
                pass

        try:
            if page == 1:
                # On page 1, fetch top 100 concurrently so exact matches are always surfaced at top
                (p1, t1), (p2, t2) = await asyncio.gather(
                    _fetch_ncm_page(client, q, 0, 50),
                    _fetch_ncm_page(client, q, 50, 50),
                )
                total = max(t1, t2)
                raw_artists = []
                seen_ids = set()
                for page_list in (p1, p2):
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
                page_slice = ranked[:page_size]
                total = max(total, len(raw_artists))
            else:
                offset = (page - 1) * page_size
                arts, t = await _fetch_ncm_page(client, q, offset, page_size)
                total = max(t, offset + len(arts))
                page_slice = arts[:page_size]

            for art in page_slice:
                if art.get("id"):
                    candidates.append(_to_candidate(art))

            # Enrich current page candidates with sample works concurrently
            if candidates:
                top_tasks = [
                    _fetch_artist_detail_works(client, c.id) for c in candidates
                ]
                works_list = await asyncio.gather(*top_tasks, return_exceptions=True)
                for c, w in zip(candidates, works_list):
                    if isinstance(w, list):
                        c.sample_works = w
        except Exception:
            pass

    total_pages = max(1, math.ceil(total / page_size)) if total > 0 else 1
    return NcmArtistSearchResponse(
        items=candidates,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
    )

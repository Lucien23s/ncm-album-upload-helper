from __future__ import annotations

import asyncio
import hashlib
import re
from typing import List, Optional, Tuple
from urllib.parse import quote_plus

from app.models import (
    AppSettings,
    CoverCandidate,
    DateResolution,
    MetadataSearchResponse,
    PlatformRelease,
)
from app.services.metadata_bandcamp import search_bandcamp
from app.services.metadata_discogs import search_discogs
from app.services.metadata_musicbrainz import search_musicbrainz
from app.services.metadata_spotify import search_spotify

# Priority order for source links: Discogs > Bandcamp > Spotify > Others
SOURCE_PRIORITY = {"Discogs": 0, "Bandcamp": 1, "Spotify": 2, "MusicBrainz": 3}

# Priority order for same-year month/day completion: Bandcamp > Spotify > MusicBrainz
DATE_FILL_PRIORITY = ["Bandcamp", "Spotify", "MusicBrainz"]

_NO_LABEL_PATTERNS = [
    re.compile(r"^not\s+on\s+label\b", re.IGNORECASE),
    re.compile(r"^\[?\s*no\s+label\s*\]?$", re.IGNORECASE),
    re.compile(r"^n/?a$", re.IGNORECASE),
    re.compile(r"^none$", re.IGNORECASE),
    re.compile(r"^self[- ]?released$", re.IGNORECASE),
]


def normalize_label(raw_label: str) -> str:
    label = (raw_label or "").strip()
    if not label:
        return ""
    for pat in _NO_LABEL_PATTERNS:
        if pat.match(label):
            return "No Label"
    return label


def _parse_date_parts(raw: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    if not raw:
        return None, None, None
    raw = raw.strip()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", raw)
    if m:
        return m.group(1), m.group(2), m.group(3)
    m2 = re.match(r"^(\d{4})-(\d{2})$", raw)
    if m2:
        return m2.group(1), m2.group(2), None
    m3 = re.match(r"^(\d{4})$", raw)
    if m3:
        return m3.group(1), None, None
    return None, None, None


def resolve_release_date(
    primary: PlatformRelease, all_candidates: List[PlatformRelease]
) -> DateResolution:
    y, mo, d = _parse_date_parts(primary.release_date)
    if not y:
        # Fallback: find earliest valid year among any candidate
        for cand in all_candidates:
            cy, cmo, cd = _parse_date_parts(cand.release_date)
            if cy:
                y, mo, d = cy, cmo, cd
                primary = cand
                break

    if not y:
        return DateResolution(
            final_date="",
            base_source=primary.platform,
            base_raw_date=primary.release_date,
            note="各平台均未获取到有效发行年份，请手动填写 YYYY-MM-DD",
        )

    if mo and d:
        return DateResolution(
            final_date=f"{y}-{mo}-{d}",
            base_source=primary.platform,
            base_raw_date=primary.release_date,
            note=f"直接采用 {primary.platform} 完整日期",
        )

    # Same-year completion following Bandcamp > Spotify > MusicBrainz
    notes = [f"年份 {y} 取自 {primary.platform} ({primary.release_date})"]
    for plat in DATE_FILL_PRIORITY:
        if plat == primary.platform:
            continue
        for cand in all_candidates:
            if cand.platform != plat:
                continue
            cy, cmo, cd = _parse_date_parts(cand.release_date)
            if cy != y:
                continue  # Different year = reissue, ignore!
            if not mo and cmo:
                mo = cmo
                if cd:
                    d = cd
                    notes.append(f"月/日补全自 {plat} ({cand.release_date})")
                else:
                    notes.append(f"月份补全自 {plat} ({cand.release_date})")
                break
            elif mo and not d and cmo == mo and cd:
                d = cd
                notes.append(f"日期补全自 {plat} ({cand.release_date})")
                break
        if mo and d:
            break

    defaulted = []
    if not mo:
        mo = "01"
        defaulted.append("月")
    if not d:
        d = "01"
        defaulted.append("日")
    if defaulted:
        notes.append(f"同年份全平台无{'/'.join(defaulted)}，默认补 01")

    return DateResolution(
        final_date=f"{y}-{mo}-{d}",
        base_source=primary.platform,
        base_raw_date=primary.release_date,
        note="；".join(notes),
    )


def choose_recommended_sources(candidates: List[PlatformRelease]) -> List[str]:
    by_platform = {}
    for c in candidates:
        if c.platform not in by_platform and c.url:
            by_platform[c.platform] = c.url

    for top_plat in ("Discogs", "Bandcamp", "Spotify"):
        if top_plat in by_platform:
            return [by_platform[top_plat]]

    # None of the top 3 found -> return all available other sources to improve review success
    return [url for url in by_platform.values() if url]


async def aggregate_metadata(
    album: str, artist: str, settings: AppSettings
) -> MetadataSearchResponse:
    query = f"{artist} {album}".strip()
    rym_url = f"https://rateyourmusic.com/search?searchterm={quote_plus(query)}&searchtype=l"

    tasks = [
        search_discogs(album, artist, token=settings.discogs_token, max_results=3),
        search_bandcamp(album, artist, max_results=2),
        search_musicbrainz(album, artist, max_results=2),
        search_spotify(
            album,
            artist,
            client_id=settings.spotify_client_id,
            client_secret=settings.spotify_client_secret,
            max_results=2,
        ),
    ]
    raw_results = await asyncio.gather(*tasks, return_exceptions=True)

    candidates: List[PlatformRelease] = []
    errors: List[str] = []

    for res in raw_results:
        if isinstance(res, Exception):
            errors.append(str(res))
            continue
        items, err = res
        candidates.extend(items)
        if err:
            errors.append(err)

    # Keep raw label for display in comparison table; store normalized label (e.g. "No Label") for form fill
    for c in candidates:
        c.normalized_label = normalize_label(c.label)

    # Sort candidates by platform priority, keeping Discogs first release at index 0
    candidates.sort(
        key=lambda c: (
            SOURCE_PRIORITY.get(c.platform, 99),
            0 if c.is_first_release else 1,
        )
    )

    recommended_index = 0
    date_resolution = (
        resolve_release_date(candidates[0], candidates) if candidates else None
    )
    recommended_sources = choose_recommended_sources(candidates)

    covers: List[CoverCandidate] = []
    seen_cover_urls = set()
    for c in candidates:
        if not c.cover_url or c.cover_url in seen_cover_urls:
            continue
        seen_cover_urls.add(c.cover_url)
        cid = hashlib.md5(c.cover_url.encode("utf-8")).hexdigest()[:10]
        covers.append(
            CoverCandidate(
                id=f"web_{cid}",
                source=c.platform,
                url=c.cover_url,
                preview_url=f"/api/cover/proxy?url={quote_plus(c.cover_url)}",
                label=f"{c.platform} ({c.edition_note or c.title})",
            )
        )

    return MetadataSearchResponse(
        query=query,
        rym_search_url=rym_url,
        candidates=candidates,
        recommended_index=recommended_index,
        date_resolution=date_resolution,
        recommended_sources=recommended_sources,
        covers=covers,
        errors=errors,
    )

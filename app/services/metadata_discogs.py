from __future__ import annotations

import re
from typing import List, Optional, Tuple
import httpx

from app.config import build_http_client
from app.models import ArtistBinding, PlatformRelease, TrackMeta

USER_AGENT = "NCMAlbumHelper/1.0 (+https://local.ncm-helper)"


def _parse_duration(dur_str: str) -> Optional[int]:
    if not dur_str:
        return None
    m = re.match(r"^\s*(\d+):(\d{1,2})\s*$", dur_str.strip())
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def _clean_discogs_artist(name: str) -> str:
    # Discogs appends disambiguation numbers like "Adventure (3)"
    return re.sub(r"\s*\(\d+\)\s*$", "", name or "").strip()


def _detect_release_type(formats: list, is_va: bool) -> Tuple[str, str]:
    descriptions = []
    for f in formats or []:
        for d in f.get("descriptions") or []:
            descriptions.append(str(d))
    raw = ", ".join(descriptions)
    lower_set = {d.lower() for d in descriptions}

    if "demo" in lower_set:
        return "Demo", raw or "Demo"
    if "compilation" in lower_set:
        return ("合集" if is_va else "精选集"), raw or "Compilation"
    if "ep" in lower_set or "mini-album" in lower_set:
        return "EP", raw or "EP"
    if "single" in lower_set:
        return "单曲", raw or "Single"
    return "专辑", raw or "Album"


def _parse_disc_and_track(position: str, fallback_idx: int) -> Tuple[int, int]:
    pos = (position or "").strip()
    # Patterns like "1-1", "2-03", "CD1-2"
    m = re.match(r"^(?:CD|Disc\s*)?(\d+)\s*[-.]\s*(\d+)$", pos, re.IGNORECASE)
    if m:
        return int(m.group(1)), int(m.group(2))
    # Pure number
    if pos.isdigit():
        return 1, int(pos)
    # Vinyl side like A1, B2 -> keep disc 1 and sequential fallback
    return 1, fallback_idx


def _normalize_discogs_date(raw: str) -> str:
    if not raw:
        return ""
    raw = raw.strip()
    # Discogs sometimes returns "1998-00-00" or "1998-05-00"
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", raw)
    if m:
        y, mo, d = m.group(1), m.group(2), m.group(3)
        if mo == "00":
            return y
        if d == "00":
            return f"{y}-{mo}"
        return f"{y}-{mo}-{d}"
    m2 = re.match(r"^(\d{4})-(\d{2})$", raw)
    if m2:
        return m2.group(1) if m2.group(2) == "00" else raw
    m3 = re.match(r"^(\d{4})", raw)
    return m3.group(1) if m3 else ""


async def _fetch_release_detail(
    client: httpx.AsyncClient,
    release_id: int,
    headers: dict,
    is_first_release: bool = False,
    edition_note: str = "",
) -> Optional[PlatformRelease]:
    resp = await client.get(
        f"https://api.discogs.com/releases/{release_id}",
        headers=headers,
        timeout=15.0,
    )
    if resp.status_code != 200:
        return None
    data = resp.json()

    artists_raw = data.get("artists") or []
    artists = [_clean_discogs_artist(a.get("name", "")) for a in artists_raw if a.get("name")]
    is_va = any(a.lower() in ("various", "various artists") for a in artists)
    if is_va:
        artists = ["Various Artists"]

    labels = data.get("labels") or []
    label_name = _clean_discogs_artist(labels[0].get("name", "")) if labels else ""

    rel_date = _normalize_discogs_date(data.get("released") or str(data.get("year") or ""))
    rel_type, raw_type = _detect_release_type(data.get("formats") or [], is_va)

    cover_url = None
    images = data.get("images") or []
    primary = [img for img in images if img.get("type") == "primary"]
    chosen_img = primary[0] if primary else (images[0] if images else None)
    if chosen_img:
        cover_url = chosen_img.get("uri") or chosen_img.get("resource_url")

    tracks: List[TrackMeta] = []
    current_disc = 1
    track_counter = 0
    for item in data.get("tracklist") or []:
        t_type = item.get("type_", "track")
        if t_type == "heading":
            heading = (item.get("title") or "").strip()
            m_disc = re.search(r"(?:CD|Disc)\s*(\d+)", heading, re.IGNORECASE)
            if m_disc:
                current_disc = int(m_disc.group(1))
                track_counter = 0
            continue
        if t_type != "track":
            continue
        track_counter += 1
        disc_num, trk_num = _parse_disc_and_track(item.get("position", ""), track_counter)
        if disc_num == 1 and current_disc > 1:
            disc_num = current_disc
        t_artists_raw = item.get("artists") or []
        t_artists = [
            ArtistBinding(name=_clean_discogs_artist(a.get("name", "")))
            for a in t_artists_raw
            if a.get("name")
        ]
        tracks.append(
            TrackMeta(
                disc=disc_num,
                track_number=trk_num,
                title=(item.get("title") or "").strip(),
                duration_sec=_parse_duration(item.get("duration", "")),
                artists=t_artists,
            )
        )

    country = data.get("country") or ""
    fmt_names = [f.get("name", "") for f in (data.get("formats") or []) if f.get("name")]
    note_parts = [p for p in [edition_note, country, "/".join(fmt_names), rel_date] if p]

    return PlatformRelease(
        platform="Discogs",
        platform_id=str(release_id),
        url=data.get("uri") or f"https://www.discogs.com/release/{release_id}",
        title=(data.get("title") or "").strip(),
        artists=artists,
        release_date=rel_date,
        label=label_name,
        release_type=rel_type,
        raw_type=raw_type,
        is_various_artists=is_va,
        is_first_release=is_first_release,
        edition_note=" · ".join(note_parts),
        description=(data.get("notes") or "").strip(),
        tracks=tracks,
        cover_url=cover_url,
    )


async def search_discogs(
    album: str,
    artist: str = "",
    token: str = "",
    max_results: int = 3,
    proxy_url: str = "",
) -> Tuple[List[PlatformRelease], Optional[str]]:
    headers = {"User-Agent": USER_AGENT}
    if token:
        headers["Authorization"] = f"Discogs token={token.strip()}"

    params = {"q": f"{artist} {album}".strip(), "per_page": 8}
    if artist:
        params["artist"] = artist
        params["release_title"] = album

    results: List[PlatformRelease] = []
    seen_release_ids = set()

    try:
        async with build_http_client(proxy_url=proxy_url) as client:
            resp = await client.get(
                "https://api.discogs.com/database/search",
                params=params,
                headers=headers,
                timeout=15.0,
            )
            if resp.status_code == 401:
                return [], "Discogs Token 无效或未授权，请在设置页检查。"
            if resp.status_code != 200:
                return [], f"Discogs 搜索失败 (HTTP {resp.status_code})"

            items = resp.json().get("results") or []
            # If strict artist+release_title returned nothing, fallback to general q
            if not items and artist:
                resp2 = await client.get(
                    "https://api.discogs.com/database/search",
                    params={"q": f"{artist} {album}".strip(), "per_page": 8},
                    headers=headers,
                    timeout=15.0,
                )
                if resp2.status_code == 200:
                    items = resp2.json().get("results") or []

            # Prefer master first so we can resolve its true first release (not the master stub!)
            masters = [it for it in items if it.get("type") == "master"]
            releases = [it for it in items if it.get("type") == "release"]

            for m in masters[:2]:
                master_id = m.get("id")
                if not master_id:
                    continue
                v_resp = await client.get(
                    f"https://api.discogs.com/masters/{master_id}/versions",
                    params={"sort": "released", "sort_order": "asc", "per_page": 10},
                    headers=headers,
                    timeout=15.0,
                )
                if v_resp.status_code != 200:
                    continue
                versions = v_resp.json().get("versions") or []
                # Filter out versions with empty/0 release year when picking earliest
                valid_versions = [
                    v for v in versions if re.match(r"^\d{4}", str(v.get("released") or ""))
                ]
                ordered_versions = valid_versions if valid_versions else versions
                for idx, v in enumerate(ordered_versions[:2]):
                    rid = v.get("id")
                    if not rid or rid in seen_release_ids:
                        continue
                    seen_release_ids.add(rid)
                    note = "首版 (Master解析)" if idx == 0 else "其他版本"
                    detail = await _fetch_release_detail(
                        client, rid, headers, is_first_release=(idx == 0), edition_note=note
                    )
                    if detail:
                        results.append(detail)
                    if len(results) >= max_results:
                        break
                if len(results) >= max_results:
                    break

            # Fill remaining slots from standalone releases if needed
            for r in releases:
                if len(results) >= max_results:
                    break
                rid = r.get("id")
                if not rid or rid in seen_release_ids:
                    continue
                seen_release_ids.add(rid)
                detail = await _fetch_release_detail(
                    client, rid, headers, is_first_release=(len(results) == 0), edition_note="独立版本"
                )
                if detail:
                    results.append(detail)

    except Exception as e:
        return results, f"Discogs 查询异常: {e}"

    return results, None


async def fetch_discogs_by_url(
    url: str,
    token: str = "",
    proxy_url: str = "",
) -> Tuple[Optional[PlatformRelease], Optional[str]]:
    headers = {"User-Agent": USER_AGENT}
    if token:
        headers["Authorization"] = f"Discogs token={token.strip()}"

    m_rel = re.search(r"discogs\.com/(?:[a-z]{2}/)?release/(\d+)", url, re.IGNORECASE)
    m_mas = re.search(r"discogs\.com/(?:[a-z]{2}/)?master/(\d+)", url, re.IGNORECASE)
    if not m_rel and not m_mas:
        return None, "无法识别 Discogs 链接，请粘贴包含 /release/数字 或 /master/数字 的地址"

    try:
        async with build_http_client(proxy_url=proxy_url) as client:
            if m_rel:
                rid = int(m_rel.group(1))
                detail = await _fetch_release_detail(
                    client, rid, headers, is_first_release=True, edition_note="直链解析"
                )
                if detail:
                    return detail, None
                return None, f"无法获取 Discogs Release {rid}（请检查 Discogs Token 或网络）"

            mid = int(m_mas.group(1))
            v_resp = await client.get(
                f"https://api.discogs.com/masters/{mid}/versions",
                params={"sort": "released", "sort_order": "asc", "per_page": 10},
                headers=headers,
                timeout=15.0,
            )
            if v_resp.status_code != 200:
                return None, f"无法获取 Discogs Master {mid} 版本列表 (HTTP {v_resp.status_code})"
            versions = v_resp.json().get("versions") or []
            valid_versions = [
                v for v in versions if re.match(r"^\d{4}", str(v.get("released") or ""))
            ]
            ordered = valid_versions if valid_versions else versions
            if not ordered:
                return None, f"Discogs Master {mid} 下未找到任何版本"
            first_rid = int(ordered[0]["id"])
            detail = await _fetch_release_detail(
                client, first_rid, headers, is_first_release=True, edition_note="首版 (Master直链解析)"
            )
            if detail:
                return detail, None
            return None, f"无法获取 Discogs 首版 Release {first_rid}"
    except Exception as e:
        return None, f"解析 Discogs 链接异常: {e}"

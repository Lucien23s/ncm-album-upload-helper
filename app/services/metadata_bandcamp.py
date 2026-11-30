from __future__ import annotations

import html as html_lib
import json
import re
from datetime import datetime
from typing import List, Optional, Tuple
import httpx
from bs4 import BeautifulSoup

from app.config import build_http_client
from app.models import ArtistBinding, PlatformRelease, TrackMeta

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

# Bandcamp's search endpoint is served on bandcamp.com and on every *.bandcamp.com
# subdomain. Bare bandcamp.com often fails or returns HTML challenges on some networks
# while subdomains (daily.bandcamp.com / bandcamp.bandcamp.com) succeed cleanly.
BANDCAMP_SEARCH_VARIANTS = [
    ("daily.bandcamp.com", "application/json"),
    ("bandcamp.bandcamp.com", "application/json"),
    ("daily.bandcamp.com", "text/plain;charset=UTF-8"),
    ("bandcamp.com", "application/json"),
]

_LAST_WORKING_VARIANT_IDX: Optional[int] = None


def _parse_iso_duration(dur: str) -> Optional[int]:
    if not dur:
        return None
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


def _clean_bandcamp_url(raw_url: str) -> str:
    url = (raw_url or "").split("?")[0].strip()
    last_http = max(url.rfind("https://"), url.rfind("http://"))
    if last_http > 0:
        url = url[last_http:]
    return url


def _extract_page_title(text: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", text or "", re.IGNORECASE | re.DOTALL)
    if m:
        return re.sub(r"\s+", " ", html_lib.unescape(m.group(1))).strip()[:50]
    return ""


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


async def _parse_bandcamp_album(
    client: httpx.AsyncClient, url: str
) -> Tuple[Optional[PlatformRelease], Optional[str]]:
    resp = await client.get(url, headers=HEADERS, timeout=15.0)
    if resp.status_code != 200:
        return None, f"HTTP {resp.status_code}"

    page_html = resp.text or ""
    tralbum = None
    m_tr = re.search(r'data-tralbum="([^"]*)"', page_html)
    if m_tr:
        try:
            tralbum = json.loads(html_lib.unescape(m_tr.group(1)))
        except Exception:
            tralbum = None

    soup = BeautifulSoup(page_html, "html.parser")
    ld = None
    ld_tag = soup.find("script", attrs={"type": "application/ld+json"})
    if ld_tag and ld_tag.string:
        try:
            ld = json.loads(ld_tag.string)
        except Exception:
            ld = None

    if not tralbum and not ld:
        page_title = _extract_page_title(page_html)
        hint = f"页面标题: {page_title}" if page_title else f"返回内容长度 {len(page_html)}"
        return None, f"未解析到专辑数据（{hint}，可能是网络/代理返回了验证页）"

    current = (tralbum or {}).get("current") or {}
    title = (current.get("title") or (ld or {}).get("name") or "").strip()
    if not title:
        return None, "页面缺少专辑标题"

    by_artist = (ld or {}).get("byArtist") or {}
    artist_name = ((tralbum or {}).get("artist") or by_artist.get("name") or "").strip()
    artists = [artist_name] if artist_name else []
    is_va = any(a.lower() in ("various", "various artists") for a in artists)
    if is_va:
        artists = ["Various Artists"]

    publisher = (ld or {}).get("publisher") or {}
    label_name = (publisher.get("name") or "").strip()

    rel_date = _parse_bandcamp_date(
        (tralbum or {}).get("album_release_date")
        or current.get("release_date")
        or (ld or {}).get("datePublished")
        or ""
    )

    # Album description: prefer tralbum-about + tralbum-credits, fallback to ld.description
    desc_parts = []
    for cls in ("tralbum-about", "tralbum-credits"):
        div = soup.find("div", class_=re.compile(rf"\b{cls}\b"))
        if div:
            txt = div.get_text("\n", strip=True)
            if txt:
                desc_parts.append(txt)
    description = "\n\n".join(desc_parts) if desc_parts else ((ld or {}).get("description") or "").strip()

    # Cover art: art_id gives exact high-res _10.jpg
    cover_url = None
    art_id = (tralbum or {}).get("art_id") or current.get("art_id")
    if art_id:
        cover_url = f"https://f4.bcbits.com/img/a{art_id}_10.jpg"
    else:
        img = (ld or {}).get("image")
        if isinstance(img, list) and img:
            img = img[0]
        if isinstance(img, str):
            cover_url = re.sub(r"_\d+(\.\w+)$", r"_10\1", img)

    # Tracklist: prefer tralbum.trackinfo (more accurate duration & numbering), fallback to ld.track
    tracks: List[TrackMeta] = []
    raw_tracks = [t for t in ((tralbum or {}).get("trackinfo") or []) if isinstance(t, dict) and t.get("title")]
    if raw_tracks:
        dashed_count = sum(1 for t in raw_tracks if not t.get("artist") and " - " in (t.get("title") or ""))
        split_titles = is_va or (len(raw_tracks) >= 2 and dashed_count >= len(raw_tracks) * 0.5)
        for idx, t_obj in enumerate(raw_tracks, start=1):
            t_name = (t_obj.get("title") or "").strip()
            t_art = (t_obj.get("artist") or "").strip()
            if t_art and t_name.lower().startswith(f"{t_art.lower()} - "):
                t_name = t_name[len(t_art) + 3:].strip()
            elif not t_art and split_titles and " - " in t_name:
                parts = t_name.split(" - ", 1)
                t_art = parts[0].strip()
                t_name = parts[1].strip()
            dur_val = t_obj.get("duration")
            dur_sec = int(round(float(dur_val))) if dur_val else None
            tracks.append(
                TrackMeta(
                    disc=1,
                    track_number=int(t_obj.get("track_num") or idx),
                    title=t_name,
                    duration_sec=dur_sec,
                    artists=[ArtistBinding(name=t_art)] if t_art else [],
                )
            )
    else:
        track_block = (ld or {}).get("track") or {}
        for idx, item in enumerate(track_block.get("itemListElement") or [], start=1):
            t_obj = item.get("item") or {}
            t_name = (t_obj.get("name") or "").strip()
            pos = item.get("position") or idx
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

    lower_t = title.lower()
    if (tralbum or {}).get("item_type") == "track" or len(tracks) == 1:
        rel_type, raw_type = "单曲", "Single"
    elif "demo" in lower_t:
        rel_type, raw_type = "Demo", "Demo"
    elif "compilation" in lower_t or is_va:
        rel_type, raw_type = ("合集" if is_va else "精选集"), "Compilation"
    elif re.search(r"\bep\b", lower_t) or (2 <= len(tracks) <= 5):
        rel_type, raw_type = "EP", "EP"
    else:
        rel_type, raw_type = "专辑", "Album"

    return (
        PlatformRelease(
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
        ),
        None,
    )


async def _find_bandcamp_album_urls(
    client: httpx.AsyncClient, q: str, max_results: int
) -> Tuple[List[str], List[str]]:
    global _LAST_WORKING_VARIANT_IDX
    album_urls: List[str] = []
    diag: List[str] = []

    indices = list(range(len(BANDCAMP_SEARCH_VARIANTS)))
    if _LAST_WORKING_VARIANT_IDX is not None and _LAST_WORKING_VARIANT_IDX in indices:
        indices.remove(_LAST_WORKING_VARIANT_IDX)
        indices.insert(0, _LAST_WORKING_VARIANT_IDX)

    body = json.dumps(
        {
            "search_text": q,
            "search_filter": "a",
            "full_page": False,
            "fan_id": None,
        }
    )

    for idx in indices:
        host, ctype = BANDCAMP_SEARCH_VARIANTS[idx]
        try:
            r = await client.post(
                f"https://{host}/api/bcsearch_public_api/1/autocomplete_elastic",
                content=body,
                headers={
                    **HEADERS,
                    "Content-Type": ctype,
                    "Accept": "application/json, text/plain, */*",
                    "Referer": f"https://{host}/",
                    "Origin": f"https://{host}",
                },
                timeout=12.0,
            )
            d = _safe_json(r)
            if d:
                _LAST_WORKING_VARIANT_IDX = idx
                items = ((d.get("auto") or {}).get("results")) or d.get("results") or []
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
                        return album_urls, []
                # Valid JSON received even if 0 albums for this query -> no need to try other hosts
                return album_urls, []
            else:
                pt = _extract_page_title(r.text)
                diag.append(f"{host}: HTTP {r.status_code}" + (f" ({pt})" if pt else " (非JSON)"))
        except Exception as e:
            diag.append(f"{host}: {type(e).__name__}")

    # Final fallback: fuzzysearch GET on daily.bandcamp.com
    try:
        r2 = await client.get(
            "https://daily.bandcamp.com/api/fuzzysearch/2/app_autocomplete",
            params={"q": q, "param_with_locations": "true"},
            headers={**HEADERS, "Accept": "application/json, text/plain, */*"},
            timeout=12.0,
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
                    return album_urls, []
            return album_urls, []
        else:
            diag.append(f"fuzzy: HTTP {r2.status_code}")
    except Exception as e:
        diag.append(f"fuzzy: {type(e).__name__}")

    return album_urls, diag


async def search_bandcamp(
    album: str,
    artist: str = "",
    max_results: int = 2,
    proxy_url: str = "",
) -> Tuple[List[PlatformRelease], Optional[str]]:
    queries = [f"{artist} {album}".strip()]
    if artist and album:
        queries.append(album.strip())

    results: List[PlatformRelease] = []
    all_diags: List[str] = []

    try:
        async with build_http_client(proxy_url=proxy_url) as client:
            album_urls: List[str] = []
            for q in queries:
                if not q:
                    continue
                album_urls, diag = await _find_bandcamp_album_urls(client, q, max_results)
                all_diags.extend(diag)
                if album_urls:
                    break

            for u in album_urls[:max_results]:
                parsed, err = await _parse_bandcamp_album(client, u)
                if parsed:
                    results.append(parsed)
                elif err:
                    all_diags.append(err)
    except Exception as e:
        return results, f"Bandcamp 查询异常: {e}"

    if not results and all_diags:
        diag_str = "; ".join(all_diags[:2])
        if "Client Challenge" in diag_str:
            return [], (
                "Bandcamp 对当前网络节点返回了反爬校验页 (Client Challenge)，后端无法自动抓取；"
                "如需 Bandcamp 资料请在浏览器中手动打开查看并复制链接到「资料来源」"
            )
        return [], (
            f"Bandcamp 检索失败（{diag_str}），"
            "可点击上方「解析专辑直链」粘贴专辑网址直接抓，或在右上角「设置」中检查代理地址后重试"
        )
    return results, None


async def fetch_bandcamp_by_url(
    url: str,
    proxy_url: str = "",
) -> Tuple[Optional[PlatformRelease], Optional[str]]:
    clean_url = _clean_bandcamp_url(url)
    if not clean_url or "bandcamp.com" not in clean_url.lower():
        return None, "请输入有效的 Bandcamp 专辑/单曲链接（包含 bandcamp.com/album/...）"
    try:
        async with build_http_client(proxy_url=proxy_url) as client:
            parsed, err = await _parse_bandcamp_album(client, clean_url)
            if parsed:
                return parsed, None
            return None, f"解析 Bandcamp 页面失败：{err or '未能提取专辑数据'}（可在右上角「设置」中检查/填写本地代理地址）"
    except Exception as e:
        return None, f"请求 Bandcamp 链接异常: {e}（可在右上角「设置」中填写代理地址）"

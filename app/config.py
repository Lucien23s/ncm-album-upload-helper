from __future__ import annotations

import inspect
import json
import os
from pathlib import Path
from typing import Dict, Optional
import httpx

from app.models import AppSettings

BASE_DIR = Path(__file__).resolve().parent.parent
_LOCAL_DATA_DIR = BASE_DIR / "data"
if (_LOCAL_DATA_DIR / "config.json").exists():
    DATA_DIR = _LOCAL_DATA_DIR
else:
    _app_local = os.environ.get("LOCALAPPDATA")
    DATA_DIR = (
        Path(_app_local) / "ncm-album-helper" / "data"
        if _app_local
        else _LOCAL_DATA_DIR
    )

TEMP_COVERS_DIR = DATA_DIR / "temp_covers"
BROWSER_PROFILE_DIR = DATA_DIR / "browser_profile"
CONFIG_FILE = DATA_DIR / "config.json"
ARTIST_CACHE_FILE = DATA_DIR / "artist_cache.json"


def normalize_proxy_url(proxy_url: str) -> str:
    clean = (proxy_url or "").strip()
    if not clean:
        return ""
    if clean.isdigit():
        return f"http://127.0.0.1:{clean}"
    if "://" not in clean:
        return f"http://{clean}"
    return clean


def build_http_client(proxy_url: str = "", **kwargs) -> httpx.AsyncClient:
    kwargs.setdefault("follow_redirects", True)
    clean_proxy = normalize_proxy_url(proxy_url)
    if clean_proxy:
        sig = inspect.signature(httpx.AsyncClient.__init__).parameters
        if "proxy" in sig:
            kwargs["proxy"] = clean_proxy
        elif "proxies" in sig:
            kwargs["proxies"] = clean_proxy
    return httpx.AsyncClient(**kwargs)


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    TEMP_COVERS_DIR.mkdir(parents=True, exist_ok=True)
    BROWSER_PROFILE_DIR.mkdir(parents=True, exist_ok=True)


def load_settings() -> AppSettings:
    ensure_dirs()
    if CONFIG_FILE.exists():
        try:
            raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            return AppSettings(**raw)
        except Exception:
            pass
    settings = AppSettings()
    save_settings(settings)
    return settings


def save_settings(settings: AppSettings) -> AppSettings:
    ensure_dirs()
    CONFIG_FILE.write_text(
        json.dumps(settings.model_dump(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return settings


def load_artist_cache() -> Dict[str, dict]:
    ensure_dirs()
    if ARTIST_CACHE_FILE.exists():
        try:
            return json.loads(ARTIST_CACHE_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_artist_cache(cache: Dict[str, dict]) -> None:
    ensure_dirs()
    ARTIST_CACHE_FILE.write_text(
        json.dumps(cache, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def remember_artist(alias_name: str, ncm_id: str, ncm_name: str) -> None:
    key = alias_name.strip().lower()
    if not key or not ncm_id:
        return
    cache = load_artist_cache()
    cache[key] = {
        "alias": alias_name.strip(),
        "ncm_id": str(ncm_id).strip(),
        "ncm_name": ncm_name.strip(),
    }
    save_artist_cache(cache)


def lookup_cached_artist(name: str) -> Optional[dict]:
    key = name.strip().lower()
    if not key:
        return None
    cache = load_artist_cache()
    return cache.get(key)


def delete_cached_artist(alias_key: str) -> None:
    cache = load_artist_cache()
    k = alias_key.strip().lower()
    if k in cache:
        del cache[k]
        save_artist_cache(cache)

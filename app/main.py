from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path
from typing import List, Optional
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from app.config import (
    BASE_DIR,
    delete_cached_artist,
    ensure_dirs,
    load_artist_cache,
    load_settings,
    remember_artist,
    save_settings,
)
from app.models import (
    AlbumUploadPayload,
    AppSettings,
    AudioScanRequest,
    AudioScanResponse,
    CoverProcessRequest,
    CoverProcessResponse,
    MetadataSearchResponse,
    NcmArtistCandidate,
)
from app.services.audio_matcher import scan_and_match_audio
from app.services.cover_processor import (
    fetch_remote_image_bytes,
    probe_remote_image,
    process_cover_to_square,
)
from app.services.metadata_aggregator import aggregate_metadata
from app.services.ncm_artist import search_ncm_artists
from app.services.ncm_uploader import uploader_manager

ensure_dirs()

app = FastAPI(title="网易云音乐专辑上传助手", version="1.0.0")


@app.middleware("http")
async def no_cache_static_middleware(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path in ("/", "/index.html", "/app.js", "/styles.css"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    return response


def _pick_folder_sync() -> str:
    code = (
        "import tkinter as tk; "
        "from tkinter import filedialog; "
        "r = tk.Tk(); r.withdraw(); r.attributes('-topmost', True); "
        "p = filedialog.askdirectory(title='选择本地无损音频文件夹'); "
        "r.destroy(); print(p or '')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=120,
    )
    return (proc.stdout or "").strip()


@app.post("/api/system/pick-folder")
async def api_pick_folder():
    try:
        loop = asyncio.get_running_loop()
        folder = await loop.run_in_executor(None, _pick_folder_sync)
        return {"path": folder}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"打开文件夹选择器失败: {e}")


@app.get("/api/settings", response_model=AppSettings)
async def api_get_settings():
    return load_settings()


@app.post("/api/settings", response_model=AppSettings)
async def api_save_settings(settings: AppSettings):
    return save_settings(settings)


@app.get("/api/artist-cache")
async def api_get_artist_cache():
    return load_artist_cache()


@app.post("/api/artist-cache")
async def api_remember_artist(alias: str, ncm_id: str, ncm_name: str):
    remember_artist(alias, ncm_id, ncm_name)
    return {"ok": True, "cache": load_artist_cache()}


@app.delete("/api/artist-cache")
async def api_delete_artist(alias: str):
    delete_cached_artist(alias)
    return {"ok": True, "cache": load_artist_cache()}


@app.get("/api/metadata/search", response_model=MetadataSearchResponse)
async def api_search_metadata(
    album: str = Query(..., min_length=1),
    artist: str = Query(default=""),
):
    settings = load_settings()
    return await aggregate_metadata(album=album, artist=artist, settings=settings)


@app.post("/api/audio/scan", response_model=AudioScanResponse)
async def api_scan_audio(req: AudioScanRequest):
    return scan_and_match_audio(req.folder_path, req.tracks)


@app.get("/api/cover/proxy")
async def api_cover_proxy(url: str = Query(...)):
    try:
        data = await fetch_remote_image_bytes(url)
        return Response(content=data, media_type="image/jpeg")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"拉取封面失败: {e}")


@app.get("/api/cover/probe")
async def api_cover_probe(url: str = Query(...)):
    w, h = await probe_remote_image(url)
    ratio = round(max(w, h) / max(1, min(w, h)), 3) if (w and h) else None
    warning = None
    if w and h:
        if min(w, h) < 500:
            warning = f"分辨率 {w}×{h} 明显低于 600×600 基准，建议换用高清封面"
        elif min(w, h) < 600:
            warning = f"分辨率 {w}×{h} 略低于 600×600，导出时将自动放大至 600×600"
    return {"width": w, "height": h, "ratio": ratio, "warning": warning}


@app.get("/api/cover/local")
async def api_cover_local(path: str = Query(...)):
    p = Path(path)
    if not p.exists() or not p.is_file():
        raise HTTPException(status_code=404, detail="本地图片不存在")
    return FileResponse(str(p))


@app.post("/api/cover/process", response_model=CoverProcessResponse)
async def api_process_cover(req: CoverProcessRequest):
    settings = load_settings()
    try:
        return await process_cover_to_square(
            url=req.url,
            local_path=req.local_path,
            mode=req.mode,
            stretch_threshold=req.stretch_threshold or settings.cover_stretch_threshold,
            min_size=req.min_size or settings.cover_min_size,
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"处理封面失败: {e}")


@app.get("/api/ncm/artists", response_model=List[NcmArtistCandidate])
async def api_search_ncm_artists(q: str = Query(..., min_length=1)):
    return await search_ncm_artists(q)


@app.post("/api/upload/open-login")
async def api_open_login():
    return await uploader_manager.open_login_page()


@app.post("/api/upload/start")
async def api_start_upload(payload: AlbumUploadPayload):
    # Remember all bound artists automatically
    for a in payload.artists:
        if a.ncm_id and not a.unlinked:
            remember_artist(a.name, a.ncm_id, a.ncm_name or a.name)
    for t in payload.tracks:
        for a in t.artists:
            if a.ncm_id and not a.unlinked:
                remember_artist(a.name, a.ncm_id, a.ncm_name or a.name)
    return await uploader_manager.start_autofill(payload)


@app.get("/api/upload/status")
async def api_upload_status():
    return uploader_manager.get_status()


static_dir = BASE_DIR / "static"
static_dir.mkdir(parents=True, exist_ok=True)
app.mount("/", StaticFiles(directory=str(static_dir), html=True), name="static")

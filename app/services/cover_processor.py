from __future__ import annotations

import hashlib
import io
from pathlib import Path
from typing import Optional, Tuple
from urllib.parse import quote_plus
import httpx
from PIL import Image

from app.config import TEMP_COVERS_DIR, build_http_client, ensure_dirs, load_settings
from app.models import CoverProcessResponse

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )
}


async def fetch_remote_image_bytes(url: str) -> bytes:
    proxy_url = load_settings().proxy_url
    async with build_http_client(proxy_url=proxy_url) as client:
        resp = await client.get(url, headers=HTTP_HEADERS, timeout=20.0)
        resp.raise_for_status()
        return resp.content


async def probe_remote_image(url: str) -> Tuple[Optional[int], Optional[int]]:
    try:
        data = await fetch_remote_image_bytes(url)
        with Image.open(io.BytesIO(data)) as im:
            return im.size
    except Exception:
        return None, None


def _recommend_pad_color(img: Image.Image) -> str:
    """Inspect border pixels brightness to choose black or white padding."""
    rgb = img.convert("RGB")
    w, h = rgb.size
    pixels = []
    step_x = max(1, w // 40)
    step_y = max(1, h // 40)
    for x in range(0, w, step_x):
        pixels.append(rgb.getpixel((x, 0)))
        pixels.append(rgb.getpixel((x, h - 1)))
    for y in range(0, h, step_y):
        pixels.append(rgb.getpixel((0, y)))
        pixels.append(rgb.getpixel((w - 1, y)))
    if not pixels:
        return "pad_black"
    avg_luma = sum(0.299 * r + 0.587 * g + 0.114 * b for r, g, b in pixels) / len(pixels)
    return "pad_white" if avg_luma >= 150 else "pad_black"


async def process_cover_to_square(
    url: Optional[str] = None,
    local_path: Optional[str] = None,
    mode: str = "auto",
    stretch_threshold: float = 1.15,
    min_size: int = 600,
) -> CoverProcessResponse:
    ensure_dirs()
    if local_path:
        raw_bytes = Path(local_path).read_bytes()
        src_key = local_path
    elif url:
        raw_bytes = await fetch_remote_image_bytes(url)
        src_key = url
    else:
        raise ValueError("必须提供封面 url 或 local_path")

    im = Image.open(io.BytesIO(raw_bytes))
    # Handle RGBA transparency cleanly
    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        bg_temp = Image.new("RGBA", im.size, (255, 255, 255, 255))
        bg_temp.paste(im, mask=im.split()[-1])
        rgb = bg_temp.convert("RGB")
    else:
        rgb = im.convert("RGB")

    orig_w, orig_h = rgb.size
    ratio = max(orig_w, orig_h) / max(1, min(orig_w, orig_h))

    warning = None
    if min(orig_w, orig_h) < 500:
        warning = f"原图分辨率 {orig_w}×{orig_h} 明显低于 600×600 基准，建议换用更清晰的来源。"
    elif min(orig_w, orig_h) < min_size:
        warning = f"原图分辨率 {orig_w}×{orig_h} 略低于 {min_size}×{min_size}，已自动等比放大至标准尺寸。"

    if ratio <= stretch_threshold:
        recommended_mode = "stretch"
    else:
        recommended_mode = _recommend_pad_color(rgb)

    applied_mode = recommended_mode if mode == "auto" else mode
    target_side = max(orig_w, orig_h, min_size)

    if applied_mode == "stretch":
        out_img = rgb.resize((target_side, target_side), Image.Resampling.LANCZOS)
    else:
        pad_color = (255, 255, 255) if applied_mode == "pad_white" else (0, 0, 0)
        scale = target_side / max(orig_w, orig_h)
        new_w = max(1, int(round(orig_w * scale)))
        new_h = max(1, int(round(orig_h * scale)))
        resized = rgb.resize((new_w, new_h), Image.Resampling.LANCZOS)
        out_img = Image.new("RGB", (target_side, target_side), pad_color)
        offset_x = (target_side - new_w) // 2
        offset_y = (target_side - new_h) // 2
        out_img.paste(resized, (offset_x, offset_y))

    digest = hashlib.md5(f"{src_key}|{applied_mode}|{target_side}".encode("utf-8")).hexdigest()[:12]
    out_path = TEMP_COVERS_DIR / f"square_{digest}.jpg"
    out_img.save(out_path, format="JPEG", quality=95, subsampling=0)

    return CoverProcessResponse(
        processed_path=str(out_path),
        preview_url=f"/api/cover/local?path={quote_plus(str(out_path))}",
        orig_width=orig_w,
        orig_height=orig_h,
        final_width=target_side,
        final_height=target_side,
        applied_mode=applied_mode,
        recommended_mode=recommended_mode,
        warning=warning,
    )

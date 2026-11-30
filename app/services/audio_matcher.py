from __future__ import annotations

import hashlib
import re
from difflib import SequenceMatcher
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote_plus

from mutagen import File as MutagenFile
from mutagen.flac import FLAC
from PIL import Image

from app.config import TEMP_COVERS_DIR, ensure_dirs
from app.models import (
    ArtistBinding,
    AudioScanResponse,
    CoverCandidate,
    LocalAudioFile,
    TrackMeta,
)

LOSSLESS_EXTS = {".flac", ".wav"}
LOSSY_EXTS = {".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wma"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}


def _clean_text(s: str) -> str:
    s = (s or "").lower()
    # Remove leading track numbers like "01 - ", "1. ", "01_"
    s = re.sub(r"^\s*(?:cd\d+[-_\s.]*)?\d{1,3}\s*[-._\s]+\s*", "", s)
    # Replace underscores with spaces and strip punctuation
    s = s.replace("_", " ")
    s = re.sub(r"[^\w\s\u4e00-\u9fff]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _infer_disc_from_path(file_path: Path, root_path: Path) -> int:
    rel_parts = file_path.relative_to(root_path).parts[:-1]
    for part in rel_parts:
        m = re.search(r"(?:cd|disc|disk)\s*0*(\d+)", part, re.IGNORECASE)
        if m:
            return int(m.group(1))
    m_file = re.match(r"^\s*(?:cd|disc)?\s*(\d+)[-_.](\d{2})\b", file_path.stem, re.IGNORECASE)
    if m_file:
        return int(m_file.group(1))
    return 1


def _infer_track_num_from_name(stem: str) -> Optional[int]:
    m_cd = re.match(r"^\s*(?:cd|disc)?\s*\d+[-_.](\d{1,2})\b", stem, re.IGNORECASE)
    if m_cd:
        return int(m_cd.group(1))
    m = re.match(r"^\s*0*(\d{1,3})(?:\s*[-._\s]|$)", stem)
    if m:
        return int(m.group(1))
    return None


def _parse_int_tag(val: Optional[str]) -> Optional[int]:
    if not val:
        return None
    m = re.match(r"^\s*(\d+)", str(val))
    return int(m.group(1)) if m else None


def _read_audio_meta(
    file_path: Path, root_path: Path, extracted_covers: List[CoverCandidate], seen_hashes: set
) -> LocalAudioFile:
    ext = file_path.suffix.lower()
    disc = _infer_disc_from_path(file_path, root_path)
    track_num = _infer_track_num_from_name(file_path.stem)
    tag_title = None
    tag_artist = None
    duration_sec = None

    try:
        audio = MutagenFile(str(file_path))
        if audio is not None:
            if hasattr(audio, "info") and getattr(audio.info, "length", None):
                duration_sec = int(round(audio.info.length))

            tags = audio.tags
            if tags:
                # Vorbis / FLAC / Easy tags
                def _get_first(keys: List[str]) -> Optional[str]:
                    for k in keys:
                        if k in tags:
                            v = tags[k]
                            if isinstance(v, list) and v:
                                return str(v[0]).strip()
                            return str(v).strip()
                    return None

                t_title = _get_first(["title", "TITLE", "TIT2"])
                t_artist = _get_first(["artist", "ARTIST", "TPE1"])
                t_trk = _get_first(["tracknumber", "TRACKNUMBER", "TRCK"])
                t_disc = _get_first(["discnumber", "DISCNUMBER", "TPOS"])

                if t_title:
                    tag_title = t_title
                if t_artist:
                    tag_artist = t_artist
                parsed_trk = _parse_int_tag(t_trk)
                if parsed_trk:
                    track_num = parsed_trk
                parsed_disc = _parse_int_tag(t_disc)
                if parsed_disc:
                    disc = parsed_disc

            # Extract embedded cover from FLAC (once per unique image hash)
            if isinstance(audio, FLAC) and audio.pictures:
                pic = audio.pictures[0]
                if pic.data:
                    h = hashlib.md5(pic.data).hexdigest()[:12]
                    if h not in seen_hashes:
                        seen_hashes.add(h)
                        ensure_dirs()
                        out_ext = ".png" if "png" in (pic.mime or "").lower() else ".jpg"
                        out_path = TEMP_COVERS_DIR / f"embedded_{h}{out_ext}"
                        out_path.write_bytes(pic.data)
                        w, he = _get_image_size(out_path)
                        extracted_covers.append(
                            _make_local_cover_candidate(
                                out_path,
                                source="音频内嵌封面",
                                label=f"内嵌于 {file_path.name}",
                                width=w,
                                height=he,
                            )
                        )
    except Exception:
        pass

    return LocalAudioFile(
        file_path=str(file_path),
        file_name=file_path.name,
        ext=ext,
        disc=disc,
        track_number=track_num,
        tag_title=tag_title,
        tag_artist=tag_artist,
        duration_sec=duration_sec,
        is_lossless=(ext in LOSSLESS_EXTS),
    )


def _get_image_size(path: Path) -> Tuple[Optional[int], Optional[int]]:
    try:
        with Image.open(path) as im:
            return im.size
    except Exception:
        return None, None


def _make_local_cover_candidate(
    path: Path,
    source: str,
    label: str,
    width: Optional[int],
    height: Optional[int],
) -> CoverCandidate:
    cid = hashlib.md5(str(path).encode("utf-8")).hexdigest()[:10]
    ratio = None
    warning = None
    if width and height:
        ratio = round(max(width, height) / max(1, min(width, height)), 3)
        if min(width, height) < 500:
            warning = f"分辨率 {width}×{height} 明显低于 600×600 基准，建议慎选"
        elif min(width, height) < 600:
            warning = f"分辨率 {width}×{height} 略低于 600×600，导出时将自动放大至 600×600"

    return CoverCandidate(
        id=f"loc_{cid}",
        source=source,
        local_path=str(path),
        preview_url=f"/api/cover/local?path={quote_plus(str(path))}",
        width=width,
        height=height,
        ratio=ratio,
        warning=warning,
        label=label,
    )


def _score_match(track: TrackMeta, f: LocalAudioFile) -> Tuple[float, List[str]]:
    score = 0.0
    issues: List[str] = []

    # 1. Disc match
    if track.disc == f.disc:
        score += 0.15
    else:
        score -= 0.20
        issues.append(f"盘号不符（曲目 Disc {track.disc} vs 音频 Disc {f.disc}）")

    # 2. Track number match
    if f.track_number is not None:
        if track.track_number == f.track_number:
            score += 0.25
        else:
            issues.append(f"音轨号不符（曲目 #{track.track_number} vs 音频 #{f.track_number}）")
    else:
        # Missing track number in filename/tag; don't heavily penalize if title matches well
        score += 0.10
        issues.append("音频未识别到音轨号")

    # 3. Title similarity (compare against both tag_title and cleaned file stem)
    t_clean = _clean_text(track.title)
    stem_clean = _clean_text(Path(f.file_name).stem)
    sim_stem = SequenceMatcher(None, t_clean, stem_clean).ratio() if t_clean and stem_clean else 0.0
    sim_tag = 0.0
    if f.tag_title:
        tag_clean = _clean_text(f.tag_title)
        sim_tag = SequenceMatcher(None, t_clean, tag_clean).ratio() if t_clean and tag_clean else 0.0
    best_sim = max(sim_stem, sim_tag)
    score += best_sim * 0.45
    if best_sim < 0.85:
        issues.append(f"标题相似度 {int(round(best_sim * 100))}%（{f.file_name}）")

    # 4. Duration match (within +-5 seconds)
    if track.duration_sec and f.duration_sec:
        diff = abs(track.duration_sec - f.duration_sec)
        if diff <= 2:
            score += 0.20
        elif diff <= 5:
            score += 0.15
        elif diff <= 15:
            score += 0.05
            issues.append(f"时长略有偏差（差 {diff}s）")
        else:
            score -= 0.15
            issues.append(f"时长偏差较大（差 {diff}s）")
    else:
        # Official metadata lacks duration -> don't penalize
        score += 0.15

    # 5. Lossless check (user requires lossless audio; lossy penalizes confidence)
    if not f.is_lossless:
        score = min(score, 0.65)
        score = max(0.0, score - 0.15)
        issues.append(f"非无损音频（{f.ext}）")

    final_score = round(max(0.0, min(1.0, score)), 3)
    if not issues and final_score >= 0.95:
        final_score = 1.0
    return final_score, issues


def scan_and_match_audio(folder_path: str, tracks: List[TrackMeta]) -> AudioScanResponse:
    root = Path(folder_path.strip().strip('"'))
    if not root.exists() or not root.is_dir():
        return AudioScanResponse(
            folder_path=folder_path,
            warnings=[f"目录不存在或无法访问: {folder_path}"],
        )

    warnings: List[str] = []
    audio_files: List[LocalAudioFile] = []
    local_covers: List[CoverCandidate] = []
    seen_cover_hashes = set()
    cue_files: List[Path] = []

    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        ext = p.suffix.lower()
        if ext in LOSSLESS_EXTS or ext in LOSSY_EXTS:
            audio_files.append(_read_audio_meta(p, root, local_covers, seen_cover_hashes))
        elif ext in IMAGE_EXTS:
            w, h = _get_image_size(p)
            rel_label = str(p.relative_to(root))
            local_covers.append(
                _make_local_cover_candidate(
                    p, source="本地文件夹", label=rel_label, width=w, height=h
                )
            )
        elif ext == ".cue":
            cue_files.append(p)

    # Sort audio files naturally by disc, track_number, filename
    audio_files.sort(
        key=lambda x: (x.disc, x.track_number if x.track_number is not None else 9999, x.file_name.lower())
    )

    lossless_files = [f for f in audio_files if f.is_lossless]
    lossy_files = [f for f in audio_files if not f.is_lossless]

    if lossy_files and not lossless_files:
        warnings.append(
            f"未检测到无损文件 (FLAC/WAV)，仅找到 {len(lossy_files)} 个有损音频。按你的标准建议暂不上传或加入 Wishlist。"
        )
    elif lossy_files:
        warnings.append(
            f"目录中混有 {len(lossy_files)} 个有损音频文件，已优先使用 {len(lossless_files)} 个无损文件进行匹配。"
        )

    if cue_files and len(lossless_files) <= len(cue_files):
        warnings.append(
            "检测到 .cue 文件且无损文件数量很少，疑似整轨音频（未分轨），无法直接上传网易云，请先分轨！"
        )

    pool = lossless_files if lossless_files else audio_files

    # If no metadata tracks provided, synthesize track list from local files
    if not tracks:
        synthesized: List[TrackMeta] = []
        disc_counters: Dict[int, int] = {}
        for f in pool:
            disc_counters[f.disc] = disc_counters.get(f.disc, 0) + 1
            t_num = f.track_number or disc_counters[f.disc]
            title = f.tag_title or re.sub(
                r"^\s*(?:cd\d+[-_\s.]*)?\d{1,3}\s*[-._\s]+\s*", "", Path(f.file_name).stem
            ).replace("_", " ").strip()
            t_artists = [ArtistBinding(name=f.tag_artist)] if f.tag_artist else []
            t_issues = [] if f.is_lossless else [f"非无损音频（{f.ext}）"]
            t_conf = 1.0 if f.is_lossless else 0.6
            synthesized.append(
                TrackMeta(
                    disc=f.disc,
                    track_number=t_num,
                    title=title or Path(f.file_name).stem,
                    duration_sec=f.duration_sec,
                    artists=t_artists,
                    file_path=f.file_path,
                    file_name=f.file_name,
                    file_duration_sec=f.duration_sec,
                    is_lossless=f.is_lossless,
                    match_confidence=t_conf,
                    match_issues=t_issues,
                )
            )
        overall_issues = [
            f"Disc {t.disc} #{t.track_number}《{t.title}》：{'; '.join(t.match_issues)}"
            for t in synthesized
            if t.match_issues
        ]
        overall_rate = (
            round(sum(t.match_confidence or 0.0 for t in synthesized) / len(synthesized) * 100, 1)
            if synthesized
            else 0.0
        )
        return AudioScanResponse(
            folder_path=str(root),
            files=audio_files,
            matched_tracks=synthesized,
            unmatched_files=[],
            local_covers=local_covers,
            warnings=warnings,
            match_rate=overall_rate,
            match_issues=overall_issues,
        )

    # Greedy best-score matching between official tracks and local audio files
    matched_tracks = [t.model_copy(deep=True) for t in tracks]
    pairs: List[Tuple[float, List[str], int, int]] = []
    for ti, trk in enumerate(matched_tracks):
        for fi, af in enumerate(pool):
            sc, issues = _score_match(trk, af)
            pairs.append((sc, issues, ti, fi))
    pairs.sort(key=lambda x: x[0], reverse=True)

    used_tracks = set()
    used_files = set()
    for sc, issues, ti, fi in pairs:
        if ti in used_tracks or fi in used_files:
            continue
        if sc < 0.25:
            continue
        af = pool[fi]
        matched_tracks[ti].file_path = af.file_path
        matched_tracks[ti].file_name = af.file_name
        matched_tracks[ti].file_duration_sec = af.duration_sec
        matched_tracks[ti].is_lossless = af.is_lossless
        matched_tracks[ti].match_confidence = sc
        matched_tracks[ti].match_issues = issues
        used_tracks.add(ti)
        used_files.add(fi)

    overall_issues: List[str] = []
    score_sum = 0.0
    for t in matched_tracks:
        if not t.file_path:
            t.match_confidence = 0.0
            t.match_issues = ["未匹配到本地音频"]
            overall_issues.append(f"Disc {t.disc} #{t.track_number}《{t.title}》：未匹配到本地音频")
        else:
            score_sum += t.match_confidence or 0.0
            if t.match_issues or (t.match_confidence or 0.0) < 0.99:
                reason = "；".join(t.match_issues) if t.match_issues else f"匹配度 {int(round((t.match_confidence or 0.0)*100))}%"
                overall_issues.append(f"Disc {t.disc} #{t.track_number}《{t.title}》：{reason}")

    unmatched_files = [af for fi, af in enumerate(pool) if fi not in used_files]
    for uf in unmatched_files:
        overall_issues.append(f"多余本地音频未匹配：{uf.file_name}")

    overall_rate = (
        round((score_sum / len(matched_tracks)) * 100, 1) if matched_tracks else 0.0
    )
    if (unmatched_files or overall_issues) and overall_rate >= 100.0:
        overall_rate = 99.0

    missing_count = sum(1 for t in matched_tracks if not t.file_path)
    if missing_count:
        warnings.append(f"有 {missing_count} 首官方曲目未匹配到本地音频文件，请手动检查或指定。")
    if unmatched_files:
        warnings.append(f"有 {len(unmatched_files)} 个本地音频未被匹配到官方曲目表（可能是 Bonus Track）。")

    return AudioScanResponse(
        folder_path=str(root),
        files=audio_files,
        matched_tracks=matched_tracks,
        unmatched_files=unmatched_files,
        local_covers=local_covers,
        warnings=warnings,
        match_rate=overall_rate,
        match_issues=overall_issues,
    )

from __future__ import annotations

from typing import List, Optional, Literal
from pydantic import BaseModel, Field


class AppSettings(BaseModel):
    discogs_token: str = ""
    spotify_client_id: str = ""
    spotify_client_secret: str = ""
    cover_stretch_threshold: float = Field(default=1.15, ge=1.0, le=2.0)
    cover_min_size: int = Field(default=600, ge=300, le=3000)
    default_genre: str = "电子"
    default_language: str = "纯音乐"
    default_title_format: str = "title_all"  # title_all / title_rym / lower / upper
    proxy_url: str = ""
    playwright_headless: bool = False


class ArtistBinding(BaseModel):
    name: str
    ncm_id: Optional[str] = None
    ncm_name: Optional[str] = None
    unlinked: bool = False  # True means enter plain text without linking artist page


class TrackMeta(BaseModel):
    disc: int = 1
    track_number: int = 1
    title: str
    duration_sec: Optional[int] = None
    artists: List[ArtistBinding] = Field(default_factory=list)
    inherit_album_artists: bool = True
    subtitle: str = ""
    translated_title: str = ""
    language: Optional[str] = None
    genres: Optional[List[str]] = None
    file_path: Optional[str] = None
    file_name: Optional[str] = None
    file_duration_sec: Optional[int] = None
    is_lossless: Optional[bool] = None
    match_confidence: Optional[float] = None
    match_issues: List[str] = Field(default_factory=list)


class CoverCandidate(BaseModel):
    id: str
    source: str  # Discogs / Bandcamp / Spotify / MusicBrainz / Local File / Audio Embedded
    url: Optional[str] = None
    local_path: Optional[str] = None
    preview_url: str
    width: Optional[int] = None
    height: Optional[int] = None
    ratio: Optional[float] = None
    warning: Optional[str] = None  # e.g. "分辨率明显低于 600×600"
    label: str = ""


class PlatformRelease(BaseModel):
    platform: str  # Discogs / Bandcamp / Spotify / MusicBrainz
    platform_id: str
    url: str
    title: str
    artists: List[str] = Field(default_factory=list)
    release_date: str = ""  # raw date YYYY / YYYY-MM / YYYY-MM-DD
    label: str = ""  # 发行公司（平台原始值，用于候选表展示）
    normalized_label: str = ""  # 规范化发行公司（如无厂牌统一为 No Label）
    release_type: str = "专辑"  # 专辑 / EP / 单曲 / 精选集 / 合集 / Demo
    raw_type: str = ""
    is_various_artists: bool = False
    is_first_release: bool = False
    edition_note: str = ""
    description: str = ""
    tracks: List[TrackMeta] = Field(default_factory=list)
    cover_url: Optional[str] = None


class DateResolution(BaseModel):
    final_date: str  # YYYY-MM-DD
    base_source: str
    base_raw_date: str
    note: str


class MetadataSearchResponse(BaseModel):
    query: str
    rym_search_url: str
    candidates: List[PlatformRelease] = Field(default_factory=list)
    recommended_index: int = 0
    date_resolution: Optional[DateResolution] = None
    recommended_sources: List[str] = Field(default_factory=list)
    covers: List[CoverCandidate] = Field(default_factory=list)
    errors: List[str] = Field(default_factory=list)


class LocalAudioFile(BaseModel):
    file_path: str
    file_name: str
    ext: str
    disc: int = 1
    track_number: Optional[int] = None
    tag_title: Optional[str] = None
    tag_artist: Optional[str] = None
    duration_sec: Optional[int] = None
    is_lossless: bool = True


class AudioScanRequest(BaseModel):
    folder_path: str
    tracks: List[TrackMeta] = Field(default_factory=list)


class AudioScanResponse(BaseModel):
    folder_path: str
    files: List[LocalAudioFile] = Field(default_factory=list)
    matched_tracks: List[TrackMeta] = Field(default_factory=list)
    unmatched_files: List[LocalAudioFile] = Field(default_factory=list)
    local_covers: List[CoverCandidate] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    match_rate: Optional[float] = None
    match_issues: List[str] = Field(default_factory=list)


class CoverProcessRequest(BaseModel):
    cover_id: Optional[str] = None
    url: Optional[str] = None
    local_path: Optional[str] = None
    mode: Literal["auto", "stretch", "pad_black", "pad_white"] = "auto"
    stretch_threshold: Optional[float] = None
    min_size: Optional[int] = None


class CoverProcessResponse(BaseModel):
    processed_path: str
    preview_url: str
    orig_width: int
    orig_height: int
    final_width: int
    final_height: int
    applied_mode: str
    recommended_mode: str
    warning: Optional[str] = None


class NcmArtistCandidate(BaseModel):
    id: str
    name: str
    alias: List[str] = Field(default_factory=list)
    avatar: Optional[str] = None
    album_size: int = 0
    music_size: int = 0
    sample_works: List[str] = Field(default_factory=list)
    url: str


class NcmArtistSearchResponse(BaseModel):
    items: List[NcmArtistCandidate] = Field(default_factory=list)
    total: int = 0
    page: int = 1
    page_size: int = 20
    total_pages: int = 1


class AlbumUploadPayload(BaseModel):
    title: str
    subtitle: str = ""
    translated_title: str = ""
    album_type: str = "专辑"  # 专辑 / EP / 单曲 / 精选集 / 合集 / Demo
    artists: List[ArtistBinding] = Field(default_factory=list)
    company: str = ""
    release_date: str = ""  # YYYY-MM-DD
    language: str = "纯音乐"
    genres: List[str] = Field(default_factory=lambda: ["电子"])
    description: str = ""
    cover_path: Optional[str] = None
    tracks: List[TrackMeta] = Field(default_factory=list)
    sources: List[str] = Field(default_factory=list)
    remark: str = ""
    is_various_artists: bool = False

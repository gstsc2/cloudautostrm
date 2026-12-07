"""独立 STRM 库 NFO 刮削器的请求与响应模型。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

ScrapeMode = Literal["missing_only", "overwrite"]
ScrapeMediaType = Literal["movie", "tv"]


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class StrmScrapeItemOut(_Out):
    id: int
    rel_path: str
    file_name: str
    dir_rel: str
    media_type: str | None = None
    title: str | None = None
    year: int | None = None
    season: int | None = None
    episode: int | None = None
    tmdb_id: int | None = None
    poster_path: str | None = None
    status: str
    locked: bool = False
    has_nfo: bool = False
    has_poster: bool = False
    error: str | None = None
    metadata_json: str | None = None
    scraped_at: datetime | None = None
    updated_at: datetime | None = None


class StrmScrapeSummaryOut(BaseModel):
    total: int = 0
    scraped: int = 0
    pending: int = 0
    failed: int = 0
    doubt: int = 0
    missing_nfo: int = 0
    locked: int = 0


class StrmScrapeListOut(BaseModel):
    total: int
    page: int
    page_size: int
    summary: StrmScrapeSummaryOut
    items: list[StrmScrapeItemOut] = Field(default_factory=list)


class StrmScrapeDirOut(BaseModel):
    dir: str
    label: str
    total: int
    missing_nfo: int
    failed: int


class StrmScrapeRunIn(BaseModel):
    mode: ScrapeMode = "missing_only"
    dir_prefix: str | None = None
    item_ids: list[int] | None = None
    download_images: bool = True
    download_episode_thumbs: bool = False
    async_mode: bool = False
    auto_refresh_index: bool = False
    concurrency: int = Field(default=3, ge=1, le=6)
    tmdb_qps: float = Field(default=5.0, ge=0.5, le=12.0)


class StrmScrapeRematchIn(BaseModel):
    media_type: ScrapeMediaType
    tmdb_id: int = Field(ge=1)
    title: str | None = Field(default=None, max_length=500)
    year: int | None = Field(default=None, ge=1900, le=2200)
    season: int | None = Field(default=None, ge=0, le=999)
    episode: int | None = Field(default=None, ge=0, le=9999)
    lock: bool = True
    rescrape: bool = True
    download_images: bool = True


class StrmScrapeLockIn(BaseModel):
    locked: bool


class StrmScrapeOrphanOut(BaseModel):
    rel_path: str
    size: int = 0
    reason: str = ""


class StrmScrapeCleanOrphansIn(BaseModel):
    rel_paths: list[str] | None = None


class StrmScrapeProgressOut(BaseModel):
    running: bool = False
    paused: bool = False
    pause_requested: bool = False
    stopped: bool = False
    stage: str = "idle"
    total: int = 0
    processed: int = 0
    scraped: int = 0
    skipped: int = 0
    failed: int = 0
    works_total: int = 0
    works_done: int = 0
    percent: int = 0
    rate_per_sec: float = 0.0
    eta_seconds: int | None = None
    elapsed_sec: float = 0.0
    tmdb_cache_hits: int = 0
    tmdb_api_calls: int = 0
    rate_limited_events: int = 0
    workers: int = 1
    tmdb_qps: float = 5.0
    current: str = ""
    started_at: str | None = None
    finished_at: str | None = None
    message: str = ""


__all__ = [
    "ScrapeMediaType",
    "ScrapeMode",
    "StrmScrapeCleanOrphansIn",
    "StrmScrapeDirOut",
    "StrmScrapeItemOut",
    "StrmScrapeListOut",
    "StrmScrapeLockIn",
    "StrmScrapeOrphanOut",
    "StrmScrapeProgressOut",
    "StrmScrapeRematchIn",
    "StrmScrapeRunIn",
    "StrmScrapeSummaryOut",
]

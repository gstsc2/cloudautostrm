"""独立 STRM 库 NFO 刮削器的请求与响应模型。"""

from __future__ import annotations

from datetime import datetime
import json
import logging
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

logger = logging.getLogger(__name__)

ScrapeMode = Literal["missing_only", "overwrite"]
ScrapeMediaType = Literal["movie", "tv"]
ScrapeStatus = Literal["pending", "scraped", "failed", "doubt"]
VALID_IDENTIFY_SOURCES = frozenset({"rule", "tmdb", "ai_hit", "ai_miss", "manual"})


def extract_identify_source(
    metadata_json: str | None,
    *,
    status: str | None = None,
    tmdb_id: int | None = None,
) -> str:
    """从 StrmScrapeItem.metadata_json 解析识别来源标签；老数据平滑推断。"""
    if metadata_json:
        try:
            data = json.loads(metadata_json)
            if isinstance(data, dict):
                raw = str(data.get("identify_source") or "").strip().lower()
                if raw in VALID_IDENTIFY_SOURCES:
                    return raw
        except (TypeError, ValueError) as exc:
            logger.debug("parse strm_scrape metadata_json identify_source skipped: %s", exc)
    st = str(status or "").strip().lower()
    if st == "scraped" and tmdb_id:
        return "tmdb"
    return "rule"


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
    identify_source: str | None = None
    scraped_at: datetime | None = None
    updated_at: datetime | None = None
    applied_count: int | None = None
    deferred_rescrape: bool | None = None

    @model_validator(mode="after")
    def _populate_identify_source(self) -> "StrmScrapeItemOut":
        if not self.identify_source:
            self.identify_source = extract_identify_source(
                self.metadata_json,
                status=self.status,
                tmdb_id=self.tmdb_id,
            )
        return self


class StrmScrapeSummaryOut(BaseModel):
    total: int = 0
    scraped: int = 0
    pending: int = 0
    failed: int = 0
    doubt: int = 0
    missing_nfo: int = 0
    locked: int = 0
    ai_fallback: int = 0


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
    statuses: list[ScrapeStatus] | None = None
    only_missing_nfo: bool = False
    q: str | None = Field(default=None, max_length=200)
    download_images: bool = True
    download_episode_thumbs: bool = False
    notify_emby: bool = True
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
    apply_to_dir: bool = False


class StrmScrapeLockIn(BaseModel):
    locked: bool


class StrmScrapeBatchLockIn(BaseModel):
    item_ids: list[int] = Field(..., min_length=1, max_length=500)
    locked: bool


class StrmScrapeBatchLockOut(BaseModel):
    ok: bool = True
    updated: int = 0
    locked: bool = False


class StrmScrapeAiPreviewIn(BaseModel):
    item_ids: list[int] | None = Field(default=None, max_length=2000)
    dir_prefix: str | None = None
    statuses: list[ScrapeStatus] | None = None
    only_missing_nfo: bool = False
    q: str | None = Field(default=None, max_length=200)
    max_works: int = Field(default=10, ge=1, le=20)


class StrmScrapeAiPreviewWorkOut(BaseModel):
    work_key: str
    sample_item_id: int
    item_ids: list[int] = Field(default_factory=list)
    item_count: int = 0
    rel_path: str
    dir_rel: str
    file_name: str
    current_status: str
    current_error: str = ""
    stage: str = "none"
    ai_status: Literal["ai_hit", "tmdb_hit", "ai_miss"] = "ai_miss"
    verified: bool = False
    media_type: str | None = None
    tmdb_id: int | None = None
    title: str | None = None
    year: int | None = None
    poster_path: str | None = None
    confidence: float = 0.0
    reason: str = ""
    elapsed_ms: int = 0
    default_approved: bool = False


class StrmScrapeAiPreviewOut(BaseModel):
    ok: bool = True
    ai_configured: bool = True
    ai_model: str = ""
    elapsed_ms: int = 0
    total_works: int = 0
    total_items: int = 0
    matched_works: int = 0
    ai_hit_works: int = 0
    tmdb_hit_works: int = 0
    unmatched_works: int = 0
    truncated_works: int = 0
    skipped_locked: int = 0
    message: str = ""
    items: list[StrmScrapeAiPreviewWorkOut] = Field(default_factory=list)


class StrmScrapeAiApprovalIn(BaseModel):
    item_ids: list[int] = Field(..., min_length=1, max_length=2000)
    media_type: ScrapeMediaType
    tmdb_id: int = Field(ge=1)
    title: str | None = Field(default=None, max_length=500)
    year: int | None = Field(default=None, ge=1870, le=2200)
    lock: bool = True
    source: Literal["ai_hit", "tmdb_hit", "ai", "tmdb"] = "ai_hit"
    reason: str | None = Field(default=None, max_length=500)


class StrmScrapeAiApplyIn(BaseModel):
    approvals: list[StrmScrapeAiApprovalIn] = Field(..., min_length=1, max_length=50)
    missed_item_ids: list[int] = Field(default_factory=list, max_length=500)
    download_images: bool = True
    download_episode_thumbs: bool = False
    notify_emby: bool = True
    concurrency: int = Field(default=3, ge=1, le=6)
    tmdb_qps: float = Field(default=5.0, ge=0.5, le=12.0)
    start_scrape: bool = True


class StrmScrapeAiApplyOut(BaseModel):
    ok: bool = True
    applied_works: int = 0
    applied_items: int = 0
    skipped_locked: int = 0
    marked_missed: int = 0
    deferred_rescrape: bool = False
    item_ids: list[int] = Field(default_factory=list)
    scrape: dict[str, Any] | None = None
    message: str = ""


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
    "ScrapeStatus",
    "StrmScrapeAiApplyIn",
    "StrmScrapeAiApplyOut",
    "StrmScrapeAiApprovalIn",
    "StrmScrapeAiPreviewIn",
    "StrmScrapeAiPreviewOut",
    "StrmScrapeAiPreviewWorkOut",
    "StrmScrapeBatchLockIn",
    "StrmScrapeBatchLockOut",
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
    "VALID_IDENTIFY_SOURCES",
    "extract_identify_source",
]

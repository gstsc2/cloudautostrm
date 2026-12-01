"""播放遥测（302 联动）Pydantic Schemas。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class PlaybackRecordCreateIn(BaseModel):
    session_id: str | None = Field(default=None, max_length=64)
    method: str = Field(default="GET", max_length=16)
    bytes_sent: int = Field(default=0, ge=0)
    resolve_ok: bool | None = None
    resolve_reason: str | None = Field(default=None, max_length=256)
    route: str = Field(default="", max_length=128)
    proxy_mode: str = Field(default="302", max_length=32)
    file_path: str | None = None
    media_title: str | None = Field(default=None, max_length=512)
    client_ip: str | None = Field(default=None, max_length=64)
    user_agent: str | None = Field(default=None, max_length=512)
    cache_hit: bool = False
    seed_source_drive: str | None = Field(default=None, max_length=64)
    seed_source_account: str | None = Field(default=None, max_length=128)
    status_code: int = 302
    auth_ms: int = 0
    rate_limit_ms: int = 0
    resolve_ms: int = 0
    output_ms: int = 0
    stream_ms: int = 0
    match_ms: int = 0
    source_ms: int = 0
    restore_ms: int = 0
    link_ms: int = 0
    total_ms: int = 0
    error_stage: str | None = Field(default=None, max_length=64)
    error_reason: str | None = None


class PlaybackRecordOut(_Out):
    id: int
    session_id: str | None = None
    method: str | None = None
    bytes_sent: int = 0
    resolve_ok: bool = True
    resolve_reason: str | None = None
    route: str
    proxy_mode: str
    file_path: str | None = None
    media_title: str | None = None
    client_ip: str | None = None
    user_agent: str | None = None
    cache_hit: bool
    seed_source_drive: str | None = None
    seed_source_account: str | None = None
    status_code: int
    auth_ms: int
    rate_limit_ms: int
    resolve_ms: int
    output_ms: int
    stream_ms: int
    match_ms: int
    source_ms: int
    restore_ms: int
    link_ms: int
    total_ms: int
    error_stage: str | None = None
    error_reason: str | None = None
    created_at: datetime


class PlaybackRecordListOut(BaseModel):
    total: int
    page: int
    page_size: int
    items: list[PlaybackRecordOut] = Field(default_factory=list)


class PlaybackTrendPointOut(BaseModel):
    bucket: str
    total: int
    cache_hits: int
    errors: int
    avg_total_ms: float


class PlaybackHotItemOut(BaseModel):
    title: str
    file_path: str | None = None
    plays: int
    cache_hits: int
    avg_ms: float
    last_played_at: datetime | None = None


class PlaybackStatsOut(BaseModel):
    hours: int
    total: int
    cache_hits: int
    cache_hit_rate: float
    errors: int
    avg_ms: dict[str, float] = Field(default_factory=dict)
    by_drive: dict[str, int] = Field(default_factory=dict)
    by_error_stage: dict[str, int] = Field(default_factory=dict)
    by_client: dict[str, int] = Field(default_factory=dict)
    by_route: dict[str, int] = Field(default_factory=dict)
    trend_granularity: str = "hour"
    trend: list[PlaybackTrendPointOut] = Field(default_factory=list)
    hot_items: list[PlaybackHotItemOut] = Field(default_factory=list)


class PlaybackSessionOut(BaseModel):
    session_id: str
    media_title: str
    file_path: str | None = None
    client: str
    client_ip: str | None = None
    drive: str | None = None
    proxy_mode: str
    request_count: int
    bytes_sent: int
    avg_link_ms: float
    cache_hits: int
    errors: int
    resolve_ok: bool
    resolve_reason: str | None = None
    started_at: datetime
    last_at: datetime


class PlaybackSessionListOut(BaseModel):
    total: int
    page: int
    page_size: int
    items: list[PlaybackSessionOut] = Field(default_factory=list)


class PlaybackAccelConfigIn(BaseModel):
    head_cache_enabled: bool | None = None
    head_cache_mb_per_file: int | None = Field(default=None, ge=2, le=64)
    head_cache_max_total_mb: int | None = Field(default=None, ge=64, le=8192)
    prefetch_chunks: int | None = Field(default=None, ge=1, le=4)


class PlaybackAccelConfigOut(BaseModel):
    head_cache_enabled: bool
    head_cache_mb_per_file: int
    head_cache_max_total_mb: int
    prefetch_chunks: int
    nginx_zero_buffering: bool = True

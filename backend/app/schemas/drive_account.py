from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class DriveAccountBase(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    drive_type: str = Field(min_length=1, max_length=64)
    cookie: str | None = None
    config: dict[str, Any] | None = None
    enabled: bool = True
    is_default: bool = False
    priority: int = Field(default=100, ge=1, le=999)
    capacity_warning_threshold: int = Field(default=85, ge=1, le=100)


class DriveAccountCreateIn(DriveAccountBase):
    pass


class DriveAccountUpdateIn(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    cookie: str | None = None
    config: dict[str, Any] | None = None
    enabled: bool | None = None
    is_default: bool | None = None
    priority: int | None = Field(default=None, ge=1, le=999)
    capacity_warning_threshold: int | None = Field(default=None, ge=1, le=100)


class DriveAccountStatusIn(BaseModel):
    enabled: bool


class DriveAccountLsdirCacheStatusOut(BaseModel):
    account_id: int
    drive_type: str = ""
    status: str = "idle"
    kind: str = ""
    source: str = ""
    savepath: str = ""
    target_dirs: int = 0
    queued_at: str | None = None
    started_at: str | None = None
    updated_at: str | None = None
    finished_at: str | None = None
    scanned_dirs: int = 0
    cached_items: int = 0
    current_path: str = ""
    pending_dirs: int = 0
    duration_ms: int = 0
    waiting: bool = False
    pending_count: int = 0
    last_error: str | None = None


class DriveAccountLsdirCacheStatusListOut(BaseModel):
    items: list[DriveAccountLsdirCacheStatusOut] = []


class DriveAccountOut(BaseModel):
    id: int
    name: str
    drive_type: str
    config: dict[str, Any] = {}
    profile: dict[str, Any] = {}
    enabled: bool
    is_default: bool
    priority: int = 100
    capacity_warning_threshold: int
    refs_updated: dict[str, int] | None = None
    token_pending: bool | None = None
    used_space: int | None = None
    total_space: int | None = None
    usage_ratio: float | None = None
    runtime_status: str | None = None
    probe_fail_count: int = 0
    last_checked_at: datetime | None = None
    profile_updated_at: datetime | None = None
    last_error: str | None = None
    has_302_path: bool = False
    lsdir_cache_base_path: str | None = None
    lsdir_cache_static_base_path: str | None = None
    strm_scan_base_path: str | None = None
    lsdir_cache_file_total: int = 0
    lsdir_cache_updated_at: datetime | None = None
    lsdir_cache_refresh: DriveAccountLsdirCacheStatusOut | None = None
    life_cursor_ts: int | None = None
    life_active_channel: str | None = None
    life_in_web_fallback: bool = False
    created_at: datetime
    updated_at: datetime


class DriveTypeOut(BaseModel):
    code: str
    drive_name: str
    class_name: str
    config_format: str = "raw"
    default_config: dict[str, Any] = {}
    config_fields: list[dict[str, Any]] = []


class DriveAccountLsdirCacheRefreshOut(BaseModel):
    account_id: int
    cleared: int = 0
    queued: bool = False
    base_path: str | None = None
    reason: str | None = None
    static_requested: bool = False
    static_queued: bool = False
    static_skipped_reason: str | None = None
    refresh_status: DriveAccountLsdirCacheStatusOut | None = None


class DriveAccountLsdirCacheRefreshIn(BaseModel):
    rescan_static: bool = False

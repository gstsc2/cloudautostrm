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
    promote_master_account_id: int | None = Field(default=None, ge=1)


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
    supports_sign_in: bool = False
    account_group: str = ""
    dl2_weight: int = 100
    dl2_max_qps: float = 0.0
    dl2_daily_redirect_limit: int = 0
    has_proxy: bool = False
    proxy_url_masked: str = ""
    dl2_in_cooldown: bool = False
    dl2_cooldown_remaining_s: int = 0
    dl2_daily_redirects: int = 0
    dl2_quota_exhausted: bool = False
    dl2_last_error: str = ""
    dl2_vip_limited: bool = False
    dl2_daily_streamed_bytes: int = 0
    dl2_throttled: bool = False
    dl2_throttle_detail: str = ""
    capacity_unknown: bool = False
    share_recently_restricted: bool = False
    share_restricted_until_unix: int = 0
    share_restricted: bool = False
    share_restricted_reason: str = ""
    share_cooldown_remaining_sec: int = 0
    active_strict_leases: int = 0
    cooldown_leases_count: int = 0
    risk_frozen: bool = False
    risk_freeze_remaining_sec: int = 0
    account_role: str = "standalone"
    master_account_id: int | None = None
    master_playback_policy: str = "master_fallback_only"
    offload_mode: str = "auto"
    replica_cache_dir: str = "/_cloudautostrm_play_cache"
    replica_quota_gb: int = 200
    storage_space: str = "personal"
    created_at: datetime
    updated_at: datetime


class DriveAccountBatchActionIn(BaseModel):
    expected_revision: str | None = Field(None, min_length=1, max_length=64)
    expected_policy_revision: int | None = Field(None, ge=1)
    account_ids: list[int] = Field(min_length=1, max_length=200)
    action: str = Field(min_length=1, max_length=32)  # enable | disable | probe | update_routing | delete
    priority: int | None = Field(default=None, ge=1, le=999)
    dl2_weight: int | None = Field(default=None, ge=0, le=100)
    dl2_max_qps: float | None = Field(default=None, ge=0.0, le=50.0)
    dl2_daily_redirect_limit: int | None = Field(default=None, ge=0, le=1_000_000)
    account_group: str | None = Field(default=None, max_length=48)
    account_role: str | None = Field(default=None, max_length=32)
    master_account_id: int | None = Field(default=None, ge=1)
    master_playback_policy: str | None = Field(default=None, max_length=32)
    offload_mode: str | None = Field(default=None, max_length=32)
    replica_cache_dir: str | None = Field(default=None, max_length=256)
    replica_quota_gb: int | None = Field(default=None, ge=0, le=1_000_000)
    storage_space: str | None = Field(default=None, max_length=16)
    proxy_url: str | None = Field(default=None, max_length=512)
    clear_proxy: bool = False
    force_delete: bool = False


class DriveAccountBatchImportItemIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    drive_type: str = Field(min_length=1, max_length=32)
    cookie: str | None = Field(default=None, max_length=16384)
    config: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True
    priority: int = Field(default=100, ge=1, le=999)
    capacity_warning_threshold: int = Field(default=85, ge=50, le=99)


class DriveAccountBatchImportIn(BaseModel):
    items: list[DriveAccountBatchImportItemIn] = Field(min_length=1, max_length=100)
    skip_existing: bool = True
    probe_after_import: bool = False


class DriveTypeOut(BaseModel):
    code: str
    drive_name: str
    class_name: str
    config_format: str = "raw"
    default_config: dict[str, Any] = {}
    config_fields: list[dict[str, Any]] = []
    supports_sign_in: bool = False
    sign_in_note: str = ""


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
    force_empty_overwrite: bool = False


class DriveAccountPreviewBrowseIn(BaseModel):
    drive_type: str = Field(min_length=1, max_length=64)
    config: dict[str, Any] | None = None
    cookie: str | None = Field(default=None, max_length=16384)
    account_id: int | None = Field(default=None, ge=1)
    path: str = Field(default="/", max_length=1024)


class DriveAccountPreviewBrowseItemOut(BaseModel):
    fid: str = ""
    name: str
    path: str
    is_dir: bool = True


class DriveAccountPreviewBrowseOut(BaseModel):
    path: str
    breadcrumbs: list[dict[str, str]] = Field(default_factory=list)
    items: list[DriveAccountPreviewBrowseItemOut] = Field(default_factory=list)
    truncated: bool = False


class DriveProtocolDiagnosticIn(BaseModel):
    sample_path: str | None = Field(default=None, max_length=512)
    include_download_probe: bool = True


class DriveProtocolDiagnosticOut(BaseModel):
    schema_version: str
    captured_at: str
    account_id: int
    drive_type: str
    channel: str
    profile: dict[str, Any] = Field(default_factory=dict)
    active_overrides: dict[str, Any] = Field(default_factory=dict)
    privacy_guarantee: str
    diagnosis: dict[str, Any] = Field(default_factory=dict)
    steps: dict[str, Any] = Field(default_factory=dict)
    http_traces: list[dict[str, Any]] = Field(default_factory=list)

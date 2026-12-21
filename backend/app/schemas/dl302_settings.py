from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator


RouteStrategy = Literal["priority", "weighted_rr", "smart", "sticky_ip", "least_used", "auto"]


class DL302SupportedDriverOut(BaseModel):
    code: str
    drive_name: str
    account_count: int = 0
    enabled_count: int = 0
    default_account_name: str | None = None
    accounts: list["DL302SupportedAccountOut"] = Field(default_factory=list)


class DL302CASTaskOut(BaseModel):
    id: int = 0
    task_id: str = ""
    drive_type: str = ""
    account: str = ""
    base_path: str = ""
    status: Literal["pending", "running", "pausing", "paused", "done", "failed", "cancelled"] = "pending"
    total_items: int = 0
    done_items: int = 0
    failed_items: int = 0
    skipped_items: int = 0
    total_bytes: int = 0
    done_bytes: int = 0
    current_item_id: int = 0
    last_error: str = ""
    created_at: str | None = None
    updated_at: str | None = None
    finished_at: str | None = None
    hashes: dict[str, str] | None = None
    rapid_hit_drives: list[str] = Field(default_factory=list)
    rapid_probed_drives: list[str] = Field(default_factory=list)


class DL302CASTaskItemOut(BaseModel):
    id: int = 0
    task_id: str = ""
    file_id: str = ""
    file_path: str = ""
    name: str = ""
    size: int = 0
    status: Literal["pending", "running", "done", "failed", "skipped", "cancelled"] = "pending"
    stage: str = ""
    stage_done: int = 0
    stage_total: int = 0
    retry_count: int = 0
    last_error: str = ""
    error_class: str = ""
    rapid_drive_types: str = ""
    hashes: dict[str, str] | None = None
    rapid_hit_drives: list[str] = Field(default_factory=list)
    rapid_probed_drives: list[str] = Field(default_factory=list)
    rapid_results: list[dict[str, object]] = Field(default_factory=list)
    created_at: str | None = None
    updated_at: str | None = None


class DL302CASTaskListOut(BaseModel):
    tasks: list[DL302CASTaskOut] = Field(default_factory=list)


class DL302SkippedAccountOut(BaseModel):
    account_id: int
    name: str
    drive_type: str = ""
    reason: str = "tv_only_no_cookie"


class DL302SupportedAccountOut(BaseModel):
    account_id: int
    account_name: str
    drive_type: str
    drive_name: str
    enabled: bool = False
    is_default: bool = False
    account_role: str = "standalone"
    dl2_weight: int = 100
    runtime_status: str | None = None
    nickname: str | None = None
    username: str | None = None
    has_302_path: bool = False
    media_base_path: str | None = None
    cache_base_path: str | None = None
    strm_scan_base_path: str | None = None
    credential_mode: str = "cookie"
    supports_302: bool = True
    supports_cas: bool = True
    supports_cas_source: bool = False
    supports_cas_target: bool = False
    unsupported_reason: str | None = None
    cas_task: DL302CASTaskOut | None = None


class DL302StrmSummaryOut(BaseModel):
    enabled: bool = False
    mode: Literal["auto", "independent"] = "auto"
    prefix_ready: bool = False
    root_exists: bool = False
    source_account_count: int = 0
    path_ready_account_count: int = 0
    path_missing_account_count: int = 0
    unsupported_account_count: int = 0
    cookie_missing_accounts: list[DL302SkippedAccountOut] = Field(default_factory=list)
    generated_file_count: int = 0
    generated_dir_count: int = 0


class ProxyTargetOut(BaseModel):
    ws_insecure_skip_verify: bool = False
    media_account_id: int = Field(0, ge=0)
    media_drive_type: str = Field("", max_length=32)
    id: str
    name: str
    type: Literal["fnos", "emby", "jellyfin", "generic"]
    target_url: str
    listen_addr: str
    path_offset: int = 0
    strm_path_map: str = ""
    rewrite_playback_info: bool = True
    bypass_intranet: bool = False
    bypass_cidrs: list[str] = Field(default_factory=list)
    block_download_endpoints: bool = False
    enabled: bool = True


class ProxyTargetIn(BaseModel):
    ws_insecure_skip_verify: bool = False
    media_account_id: int = Field(0, ge=0)
    media_drive_type: str = Field("", max_length=32)
    id: str | None = None
    name: str
    type: Literal["fnos", "emby", "jellyfin", "generic"]
    target_url: str
    listen_addr: str
    path_offset: int = 0
    strm_path_map: str = ""
    rewrite_playback_info: bool = True
    bypass_intranet: bool = False
    bypass_cidrs: list[str] = Field(default_factory=list)
    block_download_endpoints: bool = False
    enabled: bool = True


class DL302ConfigOut(BaseModel):
    proxy_url: str | None = None
    proxy_path_offset: int = -1
    intranet_cidrs: list[str] = Field(default_factory=list)
    auto_balance: bool = False
    copy_download_mode: Literal["0", "1"] = "0"
    strm_enabled: bool = False
    strm_mode: Literal["auto", "independent"] = "auto"
    strm_layout: Literal["account", "flat"] = "account"
    strm_root_dir: str = "/strm"
    strm_prefix_url: str | None = None
    strm_include_cas_root_dir: bool = False
    strm_embed_fid_anchor: bool = True
    strm_sidecar_mode: Literal["off", "incremental_subtitle", "manual_full"] = "incremental_subtitle"
    strm_mirror_sidecars: bool = False
    strm_sidecar_categories: list[Literal["subtitle", "nfo", "artwork"]] = Field(
        default_factory=lambda: ["subtitle", "nfo", "artwork"]
    )
    strm_sidecar_max_files: int = 200
    strm_sidecar_overwrite_existing: bool = False
    strm_auto_refresh_media: bool = True
    strm_source_priority: Literal["video_first", "cas_first"] = "video_first"
    cas_root_dir: str | None = None
    cas_workers: int = 4
    dl2_strm_drives: list[str] = Field(default_factory=lambda: ["cloud189"])
    dl2_route_strategy: RouteStrategy = "priority"
    dl2_prefer_cached_account: bool = True
    quark_download_api: Literal["auto", "tv", "web"] = "auto"
    quark_intranet_transport: Literal["auto", "redirect", "proxy"] = "auto"
    pan123_transport: Literal["redirect", "proxy", "wan_proxy"] = "redirect"
    pan123_ephemeral_play_mode: Literal["auto_on_50006", "always", "off"] = "off"
    guangya_transport: Literal["auto", "redirect", "proxy"] = "auto"
    quark_play_mode: Literal["all_streaming", "wan_streaming", "download"] = "download"
    quark_wan_streaming_enabled: bool = False
    quark_lan_default_quality: Literal["4k", "super", "high", "low"] = "4k"
    quark_wan_default_quality: Literal["4k", "super", "high", "low"] = "super"
    quark_streaming_fallback: Literal["fallback_raw", "strict"] = "fallback_raw"
    quark_m3u8_policy: Literal["auto", "allow", "fallback_raw"] = "auto"
    dl2_url_token: str = ""
    dl2_default_master_policy: Literal["master_fallback_only", "master_storage_only", "master_active"] = "master_fallback_only"
    dl2_sticky_scope: Literal["auto", "client_ip", "client_ip_path", "device_id"] = "auto"
    dl2_jit_timeout_sec: int = 10
    strm_summary: DL302StrmSummaryOut = Field(default_factory=DL302StrmSummaryOut)
    strm_rebuild_job_id: str | None = None
    proxy_targets: list[ProxyTargetOut] = Field(default_factory=list)


class DL302ConfigUpdateIn(BaseModel):
    proxy_url: str | None = Field(default=None)
    proxy_path_offset: int | None = Field(default=None)
    intranet_cidrs: list[str] | None = Field(default=None)
    auto_balance: bool | None = Field(default=None)
    copy_download_mode: Literal["0", "1"] | None = Field(default=None)
    strm_enabled: bool | None = Field(default=None)
    strm_mode: Literal["auto", "independent"] | None = Field(default=None)
    strm_layout: Literal["account", "flat"] | None = Field(default=None)
    strm_root_dir: str | None = Field(default=None)
    strm_prefix_url: str | None = Field(default=None)
    strm_include_cas_root_dir: bool | None = Field(default=None)
    strm_embed_fid_anchor: bool | None = Field(default=None)
    strm_sidecar_mode: Literal["off", "incremental_subtitle", "manual_full"] | None = None
    strm_mirror_sidecars: bool | None = Field(default=None)
    strm_sidecar_categories: list[Literal["subtitle", "nfo", "artwork"]] | None = Field(default=None)
    strm_sidecar_max_files: int | None = Field(default=None, ge=10, le=2000)
    strm_sidecar_overwrite_existing: bool | None = Field(default=None)
    strm_auto_refresh_media: bool | None = Field(default=None)
    strm_source_priority: Literal["video_first", "cas_first"] | None = Field(default=None)
    cas_root_dir: str | None = Field(default=None)
    cas_workers: int | None = Field(default=None)
    dl2_strm_drives: list[str] | None = Field(default=None)
    dl2_route_strategy: RouteStrategy | None = Field(default=None)
    dl2_prefer_cached_account: bool | None = Field(default=None)
    quark_download_api: Literal["auto", "tv", "web"] | None = Field(default=None)
    quark_intranet_transport: Literal["auto", "redirect", "proxy"] | None = Field(default=None)
    pan123_transport: Literal["redirect", "proxy", "wan_proxy"] | None = Field(default=None)
    pan123_ephemeral_play_mode: Literal["auto_on_50006", "always", "off"] | None = Field(default=None)
    guangya_transport: Literal["auto", "redirect", "proxy"] | None = Field(default=None)
    quark_play_mode: Literal["all_streaming", "wan_streaming", "download"] | None = Field(default=None)
    quark_wan_streaming_enabled: bool | None = Field(default=None)
    quark_lan_default_quality: Literal["4k", "super", "high", "low"] | None = Field(default=None)
    quark_wan_default_quality: Literal["4k", "super", "high", "low"] | None = Field(default=None)
    quark_streaming_fallback: Literal["fallback_raw", "strict"] | None = Field(default=None)
    quark_m3u8_policy: Literal["auto", "allow", "fallback_raw"] | None = Field(default=None)
    dl2_url_token: str | None = Field(default=None, max_length=128)
    dl2_default_master_policy: Literal["master_fallback_only", "master_storage_only", "master_active"] | None = Field(default=None)
    dl2_sticky_scope: Literal["auto", "client_ip", "client_ip_path", "device_id"] | None = Field(default=None)
    dl2_jit_timeout_sec: int | None = Field(default=None, ge=3, le=30)
    proxy_targets: list[ProxyTargetIn] | None = Field(default=None)

    @field_validator("dl2_route_strategy", mode="before")
    @classmethod
    def normalize_weighted_strategy(cls, value):
        """Accept weighted as an input alias and persist the canonical weighted_rr."""
        return "weighted_rr" if value == "weighted" else value


class DL302StrmGenerateIn(BaseModel):
    mode: Literal["auto", "independent"] | None = Field(default=None)
    persist_prefix_if_empty: bool = Field(default=True)


class DL302StrmAccountBreakdownOut(BaseModel):
    account_id: int
    name: str = ""
    drive_type: str = ""
    scan_base_paths: list[str] = Field(default_factory=list)
    cached_items: int = 0
    generated: int = 0
    warning: str | None = None


class DL302StrmGenerateOut(BaseModel):
    ok: bool = True
    mode: Literal["auto", "independent"] = "auto"
    strm_root_dir: str = "/strm"
    generated_files: int = 0
    generated_dirs: int = 0
    added_files: int = 0
    updated_files: int = 0
    removed_files: int = 0
    unchanged_files: int = 0
    skipped_accounts: int = 0
    collisions: int = 0
    skipped_unmanaged_cas_count: int = 0
    reason: str | None = None
    cookie_missing_accounts: list[DL302SkippedAccountOut] = Field(default_factory=list)
    empty_cache_accounts: list[DL302StrmAccountBreakdownOut] = Field(default_factory=list)
    account_breakdown: list[DL302StrmAccountBreakdownOut] = Field(default_factory=list)
    message: str = ""


class DL302CasGenerateIn(BaseModel):
    fast_compute: bool = Field(default=False)
    base_path: str | None = Field(default=None, max_length=1024)
    dir_paths: list[str] | None = Field(default=None)
    file_paths: list[str] | None = Field(default=None)


class DL302InternalCasRefreshIn(BaseModel):
    drive_type: str = ""
    account: str = ""
    task_id: str = ""
    # 容忍 null：较旧的 dl302 在无子目录时会把空列表序列化成 null，
    # 若此处声明为 list[str] 会直接 422，导致 CAS 输出目录缓存刷新静默丢失。
    relative_dir_paths: list[str] | None = Field(default=None)


class DL302InternalCasRefreshOut(BaseModel):
    ok: bool = True
    account_id: int = 0
    drive_type: str = ""
    account: str = ""
    savepath: str = ""
    relative_dir_paths: list[str] = Field(default_factory=list)
    queued: bool = False
    recursive: bool = False
    scanned_dirs: int = 0
    cached_items: int = 0
    message: str = ""



class DL302CasGenerateOut(BaseModel):
    ok: bool = True
    task: DL302CASTaskOut


class DL302CASRapidDryRunIn(BaseModel):
    file_path: str = Field(..., min_length=1, max_length=2000)
    target_account_ids: list[int] = Field(default_factory=list)
    allow_stream_hash: bool = False
    hashes: dict[str, str] | None = None
    file_size: int | None = None


class DL302CASRapidDryRunTargetOut(BaseModel):
    account_id: int
    drive_type: str
    probe_mode: Literal["protocol_check_only", "read_only_precheck", "unsupported"]
    confidence: Literal["protocol", "precheck", "unsupported"] = "precheck"
    matched: bool | None = None
    ready: bool = False
    file_created: bool = False
    required_hashes: list[str] = Field(default_factory=list)
    missing_hashes: list[str] = Field(default_factory=list)
    reason: str = ""


class DL302CASRapidDryRunOut(BaseModel):
    ok: bool = True
    read_only: bool = True
    file_created: bool = False
    account_id: int
    drive_type: str
    file_path: str
    file_name: str
    size: int = 0
    hash_source: Literal["cache", "cross_account_cache", "cross_account_verified", "input", "stream", "missing"] = "missing"
    hash_confidence: Literal["high", "low", "none"] = "none"
    hashes: dict[str, str] | None = None
    rapid_hit_drives: list[str] = Field(default_factory=list)
    rapid_ready_drives: list[str] = Field(default_factory=list)
    rapid_probed_drives: list[str] = Field(default_factory=list)
    existing_cas_replicas: list[str] = Field(default_factory=list)
    targets: list[DL302CASRapidDryRunTargetOut] = Field(default_factory=list)
    message: str = ""


class DL302StrmPlatformMigratePreviewIn(BaseModel):
    mode: Literal["rewrite_strm", "import_metadata"] = "rewrite_strm"
    source_dir: str | None = Field(default=None, max_length=1024)
    target_dir: str | None = Field(default=None, max_length=1024)
    account_ids: list[int] | None = Field(default=None)
    strip_prefix: str | None = Field(default=None, max_length=512)
    prepend_prefix: str | None = Field(default=None, max_length=512)
    only_matched_strm_dirs: bool = Field(default=True)
    overwrite_existing: bool = Field(default=False)
    transfer_mode: Literal["auto", "copy"] = "auto"
    # v2.55.0: 迁移闭环——缺失 NFO 自动排队 TMDB 补全（默认开启）& 可选清理目标目录已失联孤儿 .strm 与空作品文件夹（默认关闭）
    auto_queue_missing_nfo: bool = Field(default=True)
    prune_orphan_strm: bool = Field(default=False)


class DL302StrmPlatformMigrateJobIn(DL302StrmPlatformMigratePreviewIn):
    backup: bool = Field(default=True)


class DL302StrmPlatformMigrateRollbackIn(BaseModel):
    backup_filename: str = Field(..., min_length=1, max_length=255)
    target_dir: str | None = Field(default=None, max_length=1024)

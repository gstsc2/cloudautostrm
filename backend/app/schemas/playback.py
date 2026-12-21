"""播放遥测（302 联动）Pydantic Schemas。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, ValidationInfo, field_validator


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
    is_seeded: bool = False
    seed_source_label: str | None = None
    created_at: datetime | None

    @field_validator("*", mode="before")
    @classmethod
    def normalize_legacy_null(cls, value: Any, info: ValidationInfo) -> Any:
        """旧记录可能缺少统计值。仅为必填标量补零值，保留可空字段的原意。"""
        if value is None:
            scalar = cls.model_fields[info.field_name].annotation
            if scalar in (int, float, bool, str):
                return scalar()
        return value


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
    multichunk_enabled: StrictBool | None = None
    multichunk_lanes: StrictInt | None = None
    multichunk_chunk_mb: StrictInt | None = None
    shared_block_cache_enabled: StrictBool | None = None
    shared_block_cache_dir: str | None = Field(default=None, max_length=512, strict=True)
    shared_block_cache_max_gb: StrictInt | None = Field(default=None, ge=1, le=200)
    head_cache_enabled: StrictBool | None = None
    head_cache_mb_per_file: int | None = Field(default=None, ge=2, le=64)
    head_cache_max_total_mb: int | None = Field(default=None, ge=64, le=8192)
    prefetch_chunks: int | None = Field(default=None, ge=1, le=4)

    @field_validator(
        "multichunk_enabled", "multichunk_lanes", "multichunk_chunk_mb",
        "shared_block_cache_enabled", "shared_block_cache_dir", "shared_block_cache_max_gb",
    )
    @classmethod
    def validate_multichunk(cls, value: bool | int | str | None, info: ValidationInfo) -> bool | int | str:
        from app.core.playback_contract import normalize_accel_config

        key = info.field_name
        return normalize_accel_config({key: value}, strict=True)[key]


class PlaybackAccelConfigOut(BaseModel):
    multichunk_enabled: bool = True
    multichunk_lanes: int = 0
    multichunk_chunk_mb: int = 0
    shared_block_cache_enabled: bool = False
    shared_block_cache_dir: str = ""
    shared_block_cache_max_gb: int = 20
    head_cache_enabled: bool
    head_cache_mb_per_file: int
    head_cache_max_total_mb: int
    prefetch_chunks: int
    nginx_zero_buffering: bool = True


class PlaybackFirstPlayConfigIn(BaseModel):
    """v2.60.0 / v3.5.0: 首播秒开 / 增量 MediaInfo 预探测与直链预热配置写入模型（交由 normalize_playback_first_play_config 严格校验转 400）。"""

    mediainfo_preprobe_enabled: Any = Field(default=None, description="是否启用新入库 .strm 自动增量 MediaInfo 预探测（默认关闭）")
    dl2_prewarm_enabled: Any = Field(default=None, description="是否启用播放/入库自动直链预热（默认关闭，对 115 始终禁用）")
    max_changed_strm_trigger: Any = Field(default=None, description="单次最多允许多少条变更 .strm 触发自动预探测（1-500）")
    max_batch_items: Any = Field(default=None, description="单批最多预探测条数（1-30）")
    delay_seconds: Any = Field(default=None, description="入库刷新后延迟等待秒数（0-120）")
    interval_115_seconds: Any = Field(default=None, description="115 盘串行预探测最小间隔秒数（3-30）")
    interval_other_seconds: Any = Field(default=None, description="其他网盘串行预探测最小间隔秒数（2-30）")
    write_sidecar_json: Any = Field(default=None, description="预探测成功后是否零额外流量顺手落盘 *-mediainfo.json")


class PlaybackFirstPlayConfigOut(BaseModel):
    mediainfo_preprobe_enabled: bool
    dl2_prewarm_enabled: bool = False
    max_changed_strm_trigger: int
    max_batch_items: int
    delay_seconds: float
    interval_115_seconds: float
    interval_other_seconds: float
    write_sidecar_json: bool


class PlaybackSeedingSummaryOut(BaseModel):
    total: int = 0
    success: int = 0
    failed: int = 0
    seeded_accounts_count: int = 0


class PlaybackSeedingTargetOut(BaseModel):
    account_name: str
    drive: str
    total: int
    success: int
    failed: int
    ratio: float
    last_at: datetime


class PlaybackSeedingSourceOut(BaseModel):
    source_name: str
    drive: str
    total: int
    success: int
    failed: int
    ratio: float
    last_at: datetime


class PlaybackActiveLeaseOut(BaseModel):
    account_id: int
    account_name: str
    drive_type: str = ""
    active_ips: int = 0
    max_ips: int = 0


class PlaybackSeedingDashboardOut(BaseModel):
    hours: int
    summary: PlaybackSeedingSummaryOut
    by_target: list[PlaybackSeedingTargetOut] = Field(default_factory=list)
    by_source: list[PlaybackSeedingSourceOut] = Field(default_factory=list)
    active_leases: list[PlaybackActiveLeaseOut] = Field(default_factory=list)
    bound_accounts_count: int = 0
    total_active_ips: int = 0
    write_budget_snapshot: dict[str, Any] = Field(default_factory=dict)

from __future__ import annotations

from pydantic import BaseModel, Field


class ResourceSearchSourceItemOut(BaseModel):
    key: str = Field(min_length=1, max_length=32)
    enabled: bool
    configured: bool = False
    token_configured: bool = False
    password_configured: bool = False
    checkin_enabled: bool = False
    checkin_is_gambler: bool = False
    checkin_auth_paused: bool = False
    checkin_backoff_until: str | None = None
    last_checkin_at: str | None = None
    last_checkin_result: str | None = None
    drive_scopes: list[str] = Field(default_factory=list)
    default_drive_scopes: list[str] = Field(default_factory=list)
    drive_scopes_source: str = "default"
    server: str | None = Field(default=None, max_length=4096)
    username: str | None = Field(default=None, max_length=256)
    password: str | None = Field(default=None, max_length=256)
    token: str | None = Field(default=None, max_length=2048)
    tg_monitored_chats_count: int | None = None
    tg_monitor_connected: bool | None = None
    tg_monitor_running: bool | None = None
    default_channels: list[str] = Field(default_factory=list)
    default_channel_labels: dict[str, str] = Field(default_factory=dict)
    effective_channels_count: int | None = None
    proxy_mode: str | None = None
    proxy_summary: str | None = None


class ResourceSearchSourceListOut(BaseModel):
    sources: list[ResourceSearchSourceItemOut] = []


class ResourceSearchSourceUpdateIn(BaseModel):
    enabled: bool | None = None
    checkin_enabled: bool | None = None
    checkin_is_gambler: bool | None = None
    drive_scopes: list[str] | None = None
    reset_drive_scopes: bool | None = None
    server: str | None = Field(default=None, max_length=4096)
    username: str | None = Field(default=None, max_length=256)
    password: str | None = Field(default=None, max_length=256)
    token: str | None = Field(default=None, max_length=4096)


class ResourceSearchRe0CheckinIn(BaseModel):
    is_gambler: bool | None = None


class ResourceSearchSourceCheckinOut(BaseModel):
    ok: bool = False
    source_key: str = ""
    checked_today: bool = False
    points_awarded: int = 0
    my_total_days: int | None = None
    today: str | None = None
    next_reset_at: str | None = None
    message: str = ""


class TaskSuggestionAlternativeOut(BaseModel):
    shareurl: str = Field(default="", max_length=2048)
    drive_type: str | None = None
    account_name: str | None = None
    priority: int | None = None
    source: str | None = None
    taskname: str | None = None


class TaskSuggestionItemOut(BaseModel):
    taskname: str = Field(default="", max_length=512)
    shareurl: str = Field(default="", max_length=2048)
    content: str | None = None
    datetime: str | None = None
    channel: str | None = None
    source: str | None = None
    source_key: str | None = None
    # F-066: 多网盘优先级与同内容聚合字段
    drive_type: str | None = None
    account_name: str | None = None
    priority: int | None = None
    group_key: str | None = None
    group_size: int = 1
    alternatives: list[TaskSuggestionAlternativeOut] = []
    # F-067: 磁力离线标记
    requires_offline: bool = False
    offline_targets: list[dict] = []
    # v3.3.0 WP-1: 规范化去重聚合来源与透明排序分
    rank_score: int | None = None
    quality_label: str | None = None
    episode_hint: str | None = None
    merged_sources: list[str] = []


class TaskSuggestionListOut(BaseModel):
    success: bool = True
    data: list[TaskSuggestionItemOut] = []
    message: str | None = None


class TaskSuggestionVerifyIn(BaseModel):
    shareurls: list[str] = Field(min_length=1, max_length=200)
    account_name: str | None = Field(default=None, max_length=128)


class TaskSuggestionVerifyItemOut(BaseModel):
    status: str = "unknown"
    shareurl: str
    drive_type: str | None = None
    ok: bool = False
    message: str | None = None
    pdir_fid: str | None = None
    max_file_size: int | None = None
    latest_video: dict | None = None
    is_largest: bool = False


class TaskSuggestionVerifyOut(BaseModel):
    items: list[TaskSuggestionVerifyItemOut] = []
    total: int = 0
    valid: int = 0
    invalid: int = 0
    unknown: int = 0

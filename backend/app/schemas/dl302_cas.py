"""DL302 CAS 运维与自动化配置请求 Schema。"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class DL302CasTaskPurgeIn(BaseModel):
    account_id: int | None = None
    statuses: list[str] | None = Field(
        default=None,
        description="默认清理全部终态（failed/done/success/cancelled），也可指定子集",
    )


class DL302CasLegacyMigrateIn(BaseModel):
    dry_run: bool = True
    limit: int = Field(default=50, ge=1, le=200)


class DL302CasAssetCleanupIn(BaseModel):
    dry_run: bool = True
    include_remote_replicas: bool = False


class DL302CasAssetDeleteIn(BaseModel):
    store_rel_path: str = Field(min_length=1, max_length=2048)
    delete_remote_replicas: bool = False
    dry_run: bool = True


class DL302CasRemoveAccountIn(BaseModel):
    account_id: int = Field(ge=1)
    delete_remote_replicas: bool = False
    dry_run: bool = True


class CasAutomationConfigIn(BaseModel):
    enabled: bool = False
    event_trigger_enabled: bool = False
    debounce_seconds: int = Field(default=60, ge=10, le=600)
    schedule_enabled: bool = False
    schedule_hour: int = Field(default=3, ge=0, le=23)
    schedule_minute: int = Field(default=30, ge=0, le=59)
    fast_compute_only: bool = True
    max_files_per_run: int = Field(default=20, ge=1, le=500)
    max_bytes_per_run_gb: int = Field(default=50, ge=1, le=1000)
    quiet_window_enabled: bool = False
    quiet_window_start: str = "01:00"
    quiet_window_end: str = "06:30"
    account_ids: list[int] = Field(default_factory=list)
    target_account_ids: list[int] = Field(default_factory=list)
    target_account_mode: Literal["auto", "whitelist"] | None = None


class CasAutomationRunIn(BaseModel):
    account_id: int | None = None
    force_ignore_quiet: bool = True

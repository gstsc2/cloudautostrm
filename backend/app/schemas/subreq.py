"""订阅请求通道（求片 / 审批）Pydantic Schemas。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class SubreqCreateIn(BaseModel):
    channel: str = Field(default="web", max_length=64)
    external_user_id: str | None = Field(default=None, max_length=128)
    external_username: str | None = Field(default=None, max_length=255)
    chat_id: str | None = Field(default=None, max_length=128)
    reply_token: str | None = Field(default=None, max_length=255)
    media_source: str = Field(default="tmdb", max_length=32)
    media_type: str = Field(default="movie", max_length=16)
    tmdb_id: int | None = None
    title: str = Field(min_length=1, max_length=512)
    year: int | None = None
    season: int | None = Field(default=None, ge=0, le=99)
    requested_account: str | None = Field(default=None, max_length=128)
    shareurl: str | None = Field(default=None, max_length=1024)
    savepath: str | None = Field(default=None, max_length=255)
    workflow_ids: list[int] | None = None


class SubreqApproveIn(BaseModel):
    season: int | None = Field(default=None, ge=0, le=99)
    requested_account: str | None = Field(default=None, max_length=128)
    shareurl: str | None = Field(default=None, max_length=1024)
    savepath: str | None = Field(default=None, max_length=255)
    create_task: bool = True


class SubreqRejectIn(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


class SubreqRequestOut(_Out):
    id: int
    channel: str
    external_user_id: str | None = None
    external_username: str | None = None
    chat_id: str | None = None
    media_source: str
    media_type: str
    tmdb_id: int | None = None
    title: str
    year: int | None = None
    season: int | None = None
    status: str
    auto_approved: bool
    requested_account: str | None = None
    decided_by_user_id: int | None = None
    decided_at: datetime | None = None
    reject_reason: str | None = None
    linked_task_id: int | None = None
    created_at: datetime


class SubreqListOut(BaseModel):
    total: int
    page: int
    page_size: int
    items: list[SubreqRequestOut] = Field(default_factory=list)


class SubreqChannelUpdateIn(BaseModel):
    enabled: bool | None = None
    auto_approve: bool | None = None
    default_account: str | None = Field(default=None, max_length=128)
    config: dict[str, Any] | None = None


class SubreqChannelOut(_Out):
    id: int
    channel: str
    enabled: bool
    auto_approve: bool
    default_account: str | None = None
    config_json: str | None = None
    last_active_at: datetime | None = None
    updated_at: datetime


class SubreqSettingsOut(BaseModel):
    enabled: bool = True


class SubreqSettingsUpdateIn(BaseModel):
    enabled: bool | None = None

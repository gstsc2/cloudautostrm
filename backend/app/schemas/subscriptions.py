"""豆瓣订阅 + MoviePilot 订阅 Pydantic Schemas。"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class DoubanSubCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    main_category: str = Field(min_length=1, max_length=64)
    sub_category: str = Field(min_length=1, max_length=64)
    top_n: int = Field(default=20, ge=1, le=100)
    min_rating: float = Field(default=0.0, ge=0.0, le=10.0)
    target_account_name: str | None = Field(default=None, max_length=128)
    savepath: str | None = None
    enabled: bool = True
    auto_create_task: bool = False


class DoubanSubUpdateIn(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    main_category: str | None = Field(default=None, max_length=64)
    sub_category: str | None = Field(default=None, max_length=64)
    top_n: int | None = Field(default=None, ge=1, le=100)
    min_rating: float | None = Field(default=None, ge=0.0, le=10.0)
    target_account_name: str | None = None
    savepath: str | None = None
    enabled: bool | None = None
    auto_create_task: bool | None = None


class DoubanSubOut(_Out):
    id: int
    name: str
    main_category: str
    sub_category: str
    top_n: int
    min_rating: float
    target_account_name: str | None = None
    savepath: str | None = None
    enabled: bool
    auto_create_task: bool
    consecutive_failures: int
    last_synced_at: datetime | None = None
    last_error: str | None = None
    created_at: datetime


class DoubanSubItemOut(_Out):
    id: int
    subscription_id: int
    douban_id: str
    title: str
    year: int | None = None
    rating: float | None = None
    media_type: str | None = None
    tmdb_id: int | None = None
    poster_url: str | None = None
    status: str
    linked_task_id: int | None = None
    created_at: datetime


class MoviePilotSubCreateIn(BaseModel):
    mp_sub_id: str | None = Field(default=None, max_length=128)
    title: str = Field(min_length=1, max_length=512)
    media_type: str = Field(default="tv", max_length=16)
    tmdb_id: int | None = None
    year: int | None = None
    season: int | None = None
    quality_profile_id: str | None = Field(default=None, max_length=64)
    filter: dict[str, Any] | None = None
    state: str = Field(default="active", max_length=32)
    target_account_name: str | None = Field(default=None, max_length=128)
    savepath: str | None = None


class MoviePilotSubUpdateIn(BaseModel):
    title: str | None = Field(default=None, max_length=512)
    media_type: str | None = Field(default=None, max_length=16)
    tmdb_id: int | None = None
    year: int | None = None
    season: int | None = None
    quality_profile_id: str | None = None
    filter: dict[str, Any] | None = None
    state: str | None = Field(default=None, max_length=32)
    target_account_name: str | None = None
    savepath: str | None = None


class MoviePilotPullIn(BaseModel):
    base_url: str = Field(min_length=1)
    api_token: str = Field(min_length=1)
    target_account_name: str | None = None
    savepath: str | None = None


class MoviePilotSubOut(_Out):
    id: int
    mp_sub_id: str | None = None
    title: str
    media_type: str
    tmdb_id: int | None = None
    year: int | None = None
    season: int | None = None
    quality_profile_id: str | None = None
    filter_json: str | None = None
    state: str
    target_account_name: str | None = None
    savepath: str | None = None
    linked_task_id: int | None = None
    last_synced_at: datetime | None = None
    created_at: datetime

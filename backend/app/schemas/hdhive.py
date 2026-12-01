"""HDHive 账号 Pydantic Schemas（敏感凭据响应统一脱敏为 ***）。"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class HDHiveAccountCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    base_url: str = Field(default="https://hdhive.org", min_length=1)
    client_id: str | None = Field(default=None, max_length=255)
    app_secret: str | None = None
    access_token: str | None = None
    refresh_token: str | None = None
    role: str = Field(default="member", max_length=32)
    auto_unlock_max_points: int = Field(default=0, ge=0, le=100000)
    checkin_enabled: bool = True
    checkin_is_gambler: bool = False
    enabled: bool = True


class HDHiveAccountUpdateIn(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    base_url: str | None = None
    client_id: str | None = None
    app_secret: str | None = None
    access_token: str | None = None
    refresh_token: str | None = None
    role: str | None = Field(default=None, max_length=32)
    auto_unlock_max_points: int | None = Field(default=None, ge=0, le=100000)
    checkin_enabled: bool | None = None
    checkin_is_gambler: bool | None = None
    enabled: bool | None = None


class HDHiveAccountOut(_Out):
    id: int
    name: str
    base_url: str
    client_id: str | None = None
    app_secret: str | None = None
    access_token: str | None = None
    refresh_token: str | None = None
    role: str
    points: int
    auto_unlock_max_points: int
    checkin_enabled: bool
    checkin_is_gambler: bool
    enabled: bool
    last_checkin_at: datetime | None = None
    last_checkin_result: str | None = None
    last_error: str | None = None
    created_at: datetime


class HDHiveUnlockIn(BaseModel):
    resource_id: str = Field(min_length=1, max_length=128)
    cost_points: int = Field(default=0, ge=0)

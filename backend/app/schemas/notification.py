from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class NotificationConfigUpdateIn(BaseModel):
    config: dict[str, Any] | None = None


class NotificationConfigOut(BaseModel):
    config: dict[str, Any]
    default_config: dict[str, Any]
    updated_at: datetime | None = None
    auto_enabled_events: list[str] = Field(default_factory=list)


class NotificationTestIn(BaseModel):
    title: str = ""
    content: str = ""
    channels: list[str] | None = None
    event_key: str | None = None
    ctx: dict[str, Any] | None = None


class NotificationRuntimeIn(BaseModel):
    title: str
    content: str
    channels: list[str] | None = None
    source: str | None = None
    event_key: str | None = None
    ctx: dict[str, Any] | None = None


class NotificationChannelResult(BaseModel):
    channel: str
    ok: bool
    error: str | None = None
    detail_debug: str | None = None
    attempts: int | None = None


class NotificationTestOut(BaseModel):
    ok: bool = True
    message: str = ""
    results: list[NotificationChannelResult]

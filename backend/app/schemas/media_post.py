"""整理后处理链 / 外部媒体库目标的请求与响应模型（Pydantic v2）。

token 是敏感字段：
- 出参一律脱敏成 `***`（有值）或 `null`（无值），见 `mask_token`；
- 入参允许传 `***` 或空串表示「保持原值不变」，避免前端把脱敏值 / 空表单回写覆盖真 token。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


MediaTargetKind = Literal["emby", "plex", "fnv"]
MediaRefreshTrigger = Literal["manual", "post_process"]

MASKED_TOKEN = "***"


def mask_token(value: str | None) -> str | None:
    """token 出参脱敏：有值给 `***`，空值给 None。"""
    if value is None:
        return None
    return MASKED_TOKEN if str(value).strip() else None


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# ---------------------------------------------------------------- 外部媒体库目标


class MediaTargetCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    kind: MediaTargetKind
    url: str = Field(min_length=1)
    token: str | None = None
    username: str | None = Field(default=None, max_length=255)
    password: str | None = None
    secret: str | None = None
    api_key: str | None = None
    extra_config: dict[str, Any] | None = None
    library_id_or_path: str | None = None
    path_prefix: str | None = None
    enabled: bool = True


class MediaTargetUpdateIn(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    kind: MediaTargetKind | None = None
    url: str | None = Field(default=None, min_length=1)
    # 传 `***` 或空串表示保持原敏感字段不变
    token: str | None = None
    username: str | None = Field(default=None, max_length=255)
    password: str | None = None
    secret: str | None = None
    api_key: str | None = None
    extra_config: dict[str, Any] | None = None
    library_id_or_path: str | None = None
    path_prefix: str | None = None
    enabled: bool | None = None


class MediaTargetOut(_Out):
    id: int
    name: str
    kind: str
    url: str
    # 敏感字段永远是脱敏值
    token: str | None = None
    username: str | None = None
    password: str | None = None
    secret: str | None = None
    api_key: str | None = None
    extra_config: dict[str, Any] | None = None
    library_id_or_path: str | None = None
    path_prefix: str | None = None
    enabled: bool
    last_test_at: datetime | None = None
    last_test_ok: bool | None = None
    last_error: str | None = None
    created_at: datetime
    updated_at: datetime


class RemoteLibraryItemOut(BaseModel):
    id: str
    name: str
    type: str = ""
    paths: list[str] = Field(default_factory=list)


class RemoteLibrariesOut(BaseModel):
    ok: bool
    target_id: int
    kind: str
    libraries: list[RemoteLibraryItemOut] = Field(default_factory=list)
    message: str | None = None


class MediaTargetTestOut(BaseModel):
    ok: bool
    target_id: int
    kind: str
    message: str | None = None
    detail: dict[str, Any] | None = None


class MediaTargetRefreshIn(BaseModel):
    # 可选：只刷新这些路径（Plex 用目录；Emby 忽略并刷新整库条目；fnv 作为 dir_list 透传）
    paths: list[str] | None = None


class MediaTargetRefreshOut(BaseModel):
    ok: bool
    target_id: int
    kind: str
    message: str | None = None
    detail: dict[str, Any] | None = None


class MediaRefreshLogOut(_Out):
    id: int
    target_id: int
    kind: str
    trigger: str
    success: bool
    message: str | None = None
    detail: Any | None = None
    created_at: datetime


__all__ = [
    "MASKED_TOKEN",
    "MediaRefreshLogOut",
    "MediaRefreshTrigger",
    "MediaTargetCreateIn",
    "MediaTargetKind",
    "MediaTargetOut",
    "MediaTargetRefreshIn",
    "MediaTargetRefreshOut",
    "MediaTargetTestOut",
    "MediaTargetUpdateIn",
    "RemoteLibrariesOut",
    "RemoteLibraryItemOut",
    "mask_token",
]

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class OpenListConfigOut(BaseModel):
    url: str | None = None
    has_token: bool = False
    fallback_mappings: dict[str, str] = Field(default_factory=dict)
    fallback_pro_licensed: bool = True


class OpenListConfigUpdateIn(BaseModel):
    url: str | None = Field(default=None)
    token: str | None = Field(default=None)
    fallback_mappings: dict[str, str] | None = Field(default=None)


class OpenListEscapeHatchTestIn(BaseModel):
    url: str | None = Field(default=None)
    token: str | None = Field(default=None)
    fallback_mappings: dict[str, str] | None = Field(default=None)


class OpenListMappingTestResultOut(BaseModel):
    key: str
    mount_path: str
    ok: bool
    entry_count: int = 0
    message: str = ""


class OpenListEscapeHatchTestOut(BaseModel):
    ok: bool
    root_ok: bool
    message: str
    mappings: list[OpenListMappingTestResultOut] = Field(default_factory=list)


class OpenListDrivePluginStatusOut(BaseModel):
    feature_enabled: bool = False
    plugin_enabled: bool = False


class OpenListMountListIn(BaseModel):
    base_url: str = Field(default="", max_length=2048)
    token: str = Field(default="", max_length=4096)
    username: str = Field(default="", max_length=256)
    password: str = Field(default="", max_length=1024)
    account_id: int | None = None


class OpenListMountItemOut(BaseModel):
    path: str
    name: str
    native_drive_hint: bool = False
    probe_status: Literal["verified", "unverified", "failed"] = "unverified"


class OpenListMountListOut(BaseModel):
    partial: bool = False
    truncated: bool = False
    ok: bool = True
    base_url: str = ""
    mounts: list[OpenListMountItemOut] = Field(default_factory=list)

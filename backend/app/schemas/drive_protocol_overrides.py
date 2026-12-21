"""Public API for non-secret drive protocol settings."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt

DriveKey = Literal["115", "123pan", "aliyun", "quark", "uc", "cloud189", "cloud139", "baidu", "xunlei", "guangya"]


class DriveProtocolOverrideIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_agent: str | None = Field(None, max_length=512)
    app_version: str | None = Field(None, max_length=64)
    page_size: StrictInt | None = Field(None, ge=1, le=5000)
    min_interval_ms: StrictInt | None = Field(None, ge=50, le=60000)
    base_url: str | None = Field(None, max_length=2048)


class DriveProtocolOverridesPutIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    overrides: dict[DriveKey, DriveProtocolOverrideIn]
    expected_revision: str = Field(min_length=64, max_length=64)


class DriveProtocolOverrideView(DriveProtocolOverrideIn):
    target_version: str
    updated_at: str
    stale: bool


class DriveProtocolOverridesOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    overrides: dict[DriveKey, DriveProtocolOverrideView]
    allowed_fields: list[str]
    official_domain_suffixes: dict[str, list[str]]
    app_version: str
    revision: str

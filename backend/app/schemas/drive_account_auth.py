from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class DriveAccountCaptchaSubmitIn(BaseModel):
    code: str = Field(min_length=1, max_length=16)


class DriveAccountSmsStartIn(BaseModel):
    drive_type: str | None = Field(default=None, max_length=32)
    phone: str | None = Field(default=None, max_length=32)
    config: dict[str, Any] | None = None


class DriveAccountSmsSendIn(BaseModel):
    phone: str | None = Field(default=None, max_length=32)
    captcha_code: str | None = Field(default=None, max_length=16)


class DriveAccountSmsSubmitIn(BaseModel):
    code: str = Field(min_length=1, max_length=16)


class DriveAccountQrcodeStartIn(BaseModel):
    drive_type: str | None = Field(default=None, max_length=32)
    client_type: str | None = Field(default=None, max_length=32)
    config: dict[str, Any] | None = None

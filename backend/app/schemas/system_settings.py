from __future__ import annotations

from pydantic import BaseModel, Field


class SaveRuleConfigOut(BaseModel):
    enable_skip_transferred_history: bool = False


class SaveRuleConfigUpdateIn(BaseModel):
    enable_skip_transferred_history: bool | None = None


class LoginBackgroundItemOut(BaseModel):
    url: str
    title: str = ""
    year: str = ""
    rating: float | None = None
    source: str = ""


class LoginBackgroundConfigOut(BaseModel):
    mode: str = "douban"
    douban_category: str = "movie_hot"
    custom_urls: list[str] = Field(default_factory=list)
    blur_px: int = 4
    overlay_opacity: float = 0.42
    rotate_seconds: int = 12


class LoginBackgroundUpdateIn(BaseModel):
    mode: str | None = None
    douban_category: str | None = None
    custom_urls: list[str] | None = None
    blur_px: int | None = Field(default=None, ge=0, le=24)
    overlay_opacity: float | None = Field(default=None, ge=0.10, le=0.85)
    rotate_seconds: int | None = Field(default=None, ge=0, le=120)


class LoginBackgroundPublicOut(BaseModel):
    mode: str = "douban"
    douban_category: str = "movie_hot"
    blur_px: int = 4
    overlay_opacity: float = 0.42
    rotate_seconds: int = 12
    items: list[LoginBackgroundItemOut] = Field(default_factory=list)
    notice: str | None = None

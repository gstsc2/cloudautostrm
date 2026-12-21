from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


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
    blur_px: int = 0
    overlay_opacity: float = 0.32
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
    blur_px: int = 0
    overlay_opacity: float = 0.32
    rotate_seconds: int = 12
    items: list[LoginBackgroundItemOut] = Field(default_factory=list)
    notice: str | None = None


class UserUiPreferencesOut(BaseModel):
    home_layout: dict[str, Any] | None = None
    guide_dismissed: bool = False
    guide_player_copied: bool = False
    onboarding_probe_passed: bool = False
    notify_banner_dismissed: bool = False
    dl302_scene_guide_collapsed: bool = False
    drive_view_mode: str = Field(default="cards", max_length=32)
    drama_savepath_mode: Literal["transfer", "library"] | None = Field(default=None)
    task_view_prefs: dict[str, Any] = Field(default_factory=dict)
    organize_view_prefs: dict[str, Any] = Field(default_factory=dict)


class UserUiPreferencesPatchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    home_layout: dict[str, Any] | None = None
    guide_dismissed: bool | None = None
    guide_player_copied: bool | None = None
    onboarding_probe_passed: bool | None = None
    notify_banner_dismissed: bool | None = None
    dl302_scene_guide_collapsed: bool | None = None
    drive_view_mode: str | None = Field(default=None, max_length=32)
    drama_savepath_mode: Literal["transfer", "library"] | None = Field(default=None)
    task_view_prefs: dict[str, Any] | None = None
    organize_view_prefs: dict[str, Any] | None = None

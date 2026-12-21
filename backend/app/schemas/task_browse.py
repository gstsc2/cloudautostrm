from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, StrictBool


class SharePreviewIn(BaseModel):
    shareurl: str = Field(min_length=1)
    passcode: str | None = Field(default=None, max_length=64)
    pwd: str | None = Field(default=None, max_length=64)
    account_name: str | None = Field(default=None, max_length=128)
    pdir_fid: str | None = None
    dir_path: str | None = Field(default=None, max_length=1024)
    max_items: int = Field(default=200, ge=1, le=2000)
    taskname: str | None = Field(default=None, max_length=255)
    pattern: str | None = Field(default=None, max_length=255)
    replace: str | None = Field(default=None, max_length=255)
    sort_index: int | None = None
    savepath: str | None = Field(default=None, max_length=1024)
    ignore_extension: bool | None = None
    update_subdir: str | None = Field(default=None, max_length=255)
    startfid: str | None = Field(default=None, max_length=128)
    tmdb_id: int | None = None
    tmdb_media_type: str | None = Field(default=None, max_length=16)
    variety_episode_mode: str | None = Field(default=None, max_length=32)
    variety_extra_policy: str | None = Field(default=None, max_length=32)
    custom_naming_template_id: str | None = Field(default=None, max_length=64)
    exclude_keywords: list[str] | str | None = None
    tmdb_season_skip_unmatched: StrictBool = False
    allow_archives: bool = False


class SharePreviewItemOut(BaseModel):
    fid: str
    fid_token: str | None = None
    name: str
    name_re: str | None = None
    is_dir: bool
    updated_at: Any | None = None
    size: int | None = None
    children_count: int | None = None
    file_name: str | None = None
    file_name_re: str | None = None
    file_name_saved: str | None = None
    dir: bool | None = None
    include_items: int | None = None


class SharePreviewOut(BaseModel):
    drive_type: str
    suggested_account_name: str | None = None
    pwd_id: str | None = None
    pdir_fid: str | None = None
    items: list[SharePreviewItemOut] = []


class SharePreviewBatchIn(BaseModel):
    shareurls: list[str] = Field(min_length=1, max_length=50)
    account_name: str | None = Field(default=None, max_length=128)
    identify: bool = False
    allow_ai: bool = False


class SharePreviewBatchLatestOut(BaseModel):
    relpath: str | None = None
    digests: list[tuple[str, str]] = Field(default_factory=list, exclude=True)
    sha1: str | None = Field(default=None, exclude=True)
    md5: str | None = Field(default=None, exclude=True)
    etag: str | None = Field(default=None, exclude=True)
    content_hash: str | None = Field(default=None, exclude=True)
    fid: str | None = None
    name: str | None = None
    updated_at: Any | None = None
    size: int | None = None
    season: int | None = None
    episode: int | None = None


class SharePreviewBatchItemOut(BaseModel):
    identified_title: str | None = None
    identified_tmdb_id: int | None = None
    identified_media_type: str | None = None
    identified_year: int | None = None
    identified_stage: str | None = None
    preview_complete: bool = True
    preview_state: Literal["complete", "incomplete", "confirmed_invalid", "unavailable", "content_defect"] | None = None
    failure_kind: str | None = None
    incomplete_reasons: list[str] = Field(default_factory=list)
    archive_count: int = 0
    latest_episode_pair: tuple[int, int] | None = None
    shareurl: str
    drive_type: str | None = None
    ok: bool
    message: str | None = None
    suggested_account_name: str | None = None
    pdir_fid: str | None = None
    resolved_pdir_fid: str | None = None
    primary_files: list[SharePreviewBatchLatestOut] = Field(default_factory=list, exclude=True)
    latest_video: SharePreviewBatchLatestOut | None = None
    latest_primary_video: SharePreviewBatchLatestOut | None = None
    latest_uploaded_video: SharePreviewBatchLatestOut | None = None
    derivative_sample_names: list[str] = Field(default_factory=list)
    sample_directories: dict[str, list[str]] = Field(default_factory=dict)
    video_count: int | None = None
    total_bytes: int | None = None
    max_file_size: int | None = None
    sample_names: list[str] = Field(default_factory=list)
    episode_pairs: list[tuple[int, int]] = Field(default_factory=list)
    share_title: str | None = None
    root_dir_names: list[str] = Field(default_factory=list)
    share_created_at: str | None = None
    share_expires_at: str | None = None
    remaining_seconds: int | None = None
    expire_type: str | None = None
    publisher_id: str | None = None


class SharePreviewBatchOut(BaseModel):
    items: list[SharePreviewBatchItemOut] = []


class DriveBrowseIn(BaseModel):
    dir_path: str = Field(min_length=1, max_length=1024)
    account_name: str | None = Field(default=None, max_length=128)
    shareurl: str | None = None
    max_items: int = Field(default=200, ge=1, le=2000)


class DriveBrowseItemOut(BaseModel):
    fid: str
    name: str
    is_dir: bool
    updated_at: Any | None = None
    size: int | None = None
    include_items: int | None = None
    file_name: str | None = None
    dir: bool | None = None


class DriveBrowsePathOut(BaseModel):
    fid: str
    name: str


class DriveBrowseOut(BaseModel):
    account_name: str
    drive_type: str | None = None
    dir_path: str
    base_path: str | None = None
    exists: bool = True
    pdir_fid: str | None = None
    items: list[DriveBrowseItemOut] = []
    paths: list[DriveBrowsePathOut] = []


class DriveMkdirIn(BaseModel):
    dir_path: str = Field(min_length=1, max_length=1024)
    account_name: str | None = Field(default=None, max_length=128)
    shareurl: str | None = None


class DriveMkdirOut(BaseModel):
    account_name: str
    dir_path: str
    response: dict[str, Any] = {}

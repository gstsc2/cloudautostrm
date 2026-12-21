from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, StrictBool, StrictInt, field_validator, model_validator


def validate_selection(extra):
    if extra is None or "selected_fids" not in extra:
        return extra
    raw = extra["selected_fids"]
    if not isinstance(raw, list) or not raw or any(not isinstance(x, str) or not x.strip() for x in raw):
        raise ValueError("勾选文件列表无效，请重新选择文件")
    return {**extra, "selected_fids": list(dict.fromkeys(x.strip() for x in raw))}


class TaskBase(BaseModel):
    _selection = field_validator("extra")(validate_selection)
    task_type: str = Field(default="drama", max_length=32)
    taskname: str = Field(min_length=1, max_length=255)
    shareurl: str = Field(default="")
    shareurls: list[str] | None = None
    savepath: str = Field(min_length=1, max_length=255)
    sync_task_uids: list[str] | None = None
    pattern: str | None = Field(default=None, max_length=255)
    replace: str | None = Field(default=None, max_length=255)
    enddate: str | None = Field(default=None, max_length=32)
    ignore_extension: bool = False
    sort_index: int | None = None
    startfid: str | None = Field(default=None, max_length=128)
    account_name: str | None = Field(default=None, max_length=128)
    update_subdir: str | None = Field(default=None, max_length=255)
    tmdb_id: int | None = None
    tmdb_media_type: str | None = Field(default=None, max_length=8)
    enabled: bool = True
    addition: dict[str, Any] = {}
    extra: dict[str, Any] = {}


class TaskCreateIn(TaskBase):
    task_uid: str | None = Field(default=None, max_length=64)
    force: bool = False


class TaskUpdateIn(BaseModel):
    _selection = field_validator("extra")(validate_selection)
    task_type: str | None = Field(default=None, max_length=32)
    taskname: str | None = Field(default=None, min_length=1, max_length=255)
    shareurl: str | None = None
    shareurls: list[str] | None = None
    savepath: str | None = Field(default=None, min_length=1, max_length=255)
    sync_task_uids: list[str] | None = None
    pattern: str | None = Field(default=None, max_length=255)
    replace: str | None = Field(default=None, max_length=255)
    enddate: str | None = Field(default=None, max_length=32)
    ignore_extension: bool | None = None
    sort_index: int | None = None
    startfid: str | None = Field(default=None, max_length=128)
    account_name: str | None = Field(default=None, max_length=128)
    update_subdir: str | None = Field(default=None, max_length=255)
    tmdb_id: int | None = None
    tmdb_media_type: str | None = Field(default=None, max_length=8)
    enabled: bool | None = None
    addition: dict[str, Any] | None = None
    extra: dict[str, Any] | None = None


class TaskStatusIn(BaseModel):
    enabled: bool


class TaskShareUrlOut(BaseModel):
    url: str
    status: str = "unknown"
    reason: str | None = None
    last_checked_at: str | None = None
    added_at: str | None = None
    source: str | None = None
    drive_type: str | None = None
    kind: str | None = None
    is_active: bool = False


class TaskShareUrlsCheckItemOut(BaseModel):
    url: str
    ok: bool
    message: str | None = None
    status: str = "unknown"
    latest_video: dict[str, Any] | None = None


class TaskShareUrlsCheckOut(BaseModel):
    items: list[TaskShareUrlsCheckItemOut] = []


class TaskShareUrlsCheckIn(BaseModel):
    shareurls: list[str] | None = None


class TaskShareUrlActivateIn(BaseModel):
    shareurl: str = Field(min_length=1)
    expected_binding_version: int | None = None
    manual_override_work: bool = False
    learn_alias: bool = False


class TaskExecutionOut(BaseModel):
    id: int
    task_id: int
    status: str
    started_at: datetime
    finished_at: datetime | None = None
    tree_summary: str | None = None
    message: str | None = None
    stage: str | None = None
    run_log: str | None = None
    adapter_snapshot: dict[str, Any] = {}
    plugins_snapshot: list[dict[str, Any]] = []
    event_kind: str = "execution"
    event_label: str | None = None


class EpisodeSlotConflictOut(BaseModel):
    id: int
    conflict_code: str
    v1_row_id: int | None
    account_id: int | None
    detail: dict[str, int]
    resolved: bool
    created_at: datetime
    updated_at: datetime


class EpisodeSlotConflictsOut(BaseModel):
    task_id: int
    status: str
    unresolved_count: int
    items: list[EpisodeSlotConflictOut]
    next_cursor: int | None
    diagnostics: dict[str, Any] | None = None


class DramaUpdateProgressOut(BaseModel):
    available: bool = False
    slots_verified: bool = True
    tmdb_season: int | None = None
    tmdb_episode: int | None = None
    saved_season: int | None = None
    saved_episode: int | None = None
    behind_episodes: int | None = None
    missing_episodes: list[int] = []
    is_latest: bool | None = None
    snapshot_captured_at: datetime | None = None
    segment_evidence: list[dict[str, Any]] = []
    reason: str | None = None
    progress_evidence: dict[str, Any] | None = None
    pending_import: list[int] | None = None
    library_confirmed: bool | None = None
    auto_delete_allowed: bool | None = None
    transfer_candidates: list[tuple[int, int]] | None = None


class TaskOut(BaseModel):
    id: int
    task_uid: str
    task_type: str
    taskname: str
    shareurl: str
    savepath: str
    sync_task_uids: list[str] = []
    pattern: str | None = None
    replace: str | None = None
    enddate: str | None = None
    ignore_extension: bool
    sort_index: int | None = None
    startfid: str | None = None
    account_name: str | None = None
    update_subdir: str | None = None
    shareurl_ban: str | None = None
    shareurls: list[TaskShareUrlOut] = []
    tmdb_id: int | None = None
    tmdb_media_type: str | None = None
    tmdb_status: str | None = None
    tmdb_is_ended: bool | None = None
    tmdb_poster_path: str | None = None
    tmdb_next_air_date: str | None = None
    subscription_completed: bool = False
    drama_update_progress: DramaUpdateProgressOut | None = None
    progress_evidence: dict[str, Any] | None = None
    next_scheduled_check_hint: str | None = None
    enabled: bool
    addition: dict[str, Any] = {}
    extra: dict[str, Any] = {}
    executions: list[TaskExecutionOut] = []
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def _progress_summary(self):
        if self.progress_evidence is None and self.drama_update_progress is not None:
            self.progress_evidence = self.drama_update_progress.progress_evidence
        if self.next_scheduled_check_hint is None and self.progress_evidence:
            if self.progress_evidence.get("state") == "anchor_pending":
                self.next_scheduled_check_hint = "起始文件待确认，暂停自动转存"
            elif self.tmdb_is_ended and self.progress_evidence.get("idle") and (
                    self.extra.get("runweek_mode") == "auto" or not self.extra.get("runweek")):
                self.next_scheduled_check_hint = "已完结并追平，暂停定时检查，可手动运行"
        return self


class StopCompletedDramaTasksOut(BaseModel):
    checked: int = 0
    matched: int = 0
    stopped: int = 0
    deleted: int = 0
    task_ids: list[int] = []


class SavepathSnapshotSyncItemOut(BaseModel):
    task_id: int
    task_uid: str
    taskname: str
    ok: bool
    message: str | None = None


class SavepathSnapshotSyncOut(BaseModel):
    checked: int = 0
    synced: int = 0
    skipped: int = 0
    failed: int = 0
    items: list[SavepathSnapshotSyncItemOut] = []


class TaskGapFillSlotOut(BaseModel):
    slot_key: str
    season: int
    episode: int
    state: str
    state_label: str
    delay_reason: str
    wait_deadline_at: str | None = None
    next_retry_at: str | None = None
    cloud_file_present: bool = False
    media_library_confirmed: bool = False
    has_deferred_upgrade: bool = False
    upgrade_handoff_status: str = ""


class TaskGapFillConfigOut(BaseModel):
    enabled: bool = False
    search_budget_per_run: int = 3
    search_backoff_minutes: int = 60
    allow_low_quality_after_deadline: bool = True
    target_quality: str | None = None
    wait_max_hours: int | None = None
    wait_cutoff_time: str | None = None
    min_episode: int | None = None
    max_episode: int | None = None


class TaskGapFillOut(BaseModel):
    task_id: int
    task_uid: str
    taskname: str
    tmdb_id: int | None = None
    eligible_for_auto_fill: bool = False
    auto_fill_enabled: bool = False
    ineligible_reason: str = ""
    target_season: int | None = None
    config: TaskGapFillConfigOut
    expected_aired_episodes: list[int] = []
    confirmed_episodes: list[int] = []
    missing_episodes: list[int] = []
    next_gap_episode: int | None = None
    slots: list[TaskGapFillSlotOut] = []
    counts: dict[str, int] = {}
    summary_text: str = ""


class TaskGapFillConfigUpdateIn(BaseModel):
    enabled: StrictBool | None = None
    search_budget_per_run: StrictInt | None = Field(default=None, ge=1, le=20)
    search_backoff_minutes: StrictInt | None = Field(default=None, ge=1, le=1440)
    allow_low_quality_after_deadline: StrictBool | None = None
    target_quality: str | None = None
    wait_max_hours: StrictInt | None = Field(default=None, ge=0, le=72)
    wait_cutoff_time: str | None = None
    min_episode: StrictInt | None = Field(default=None, ge=1, le=2000)
    max_episode: StrictInt | None = Field(default=None, ge=1, le=2000)

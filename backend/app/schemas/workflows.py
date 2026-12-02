"""工作流编排引擎 Pydantic Schemas。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class WorkflowStepConfig(BaseModel):
    module: str = Field(min_length=1, max_length=64)
    name: str | None = Field(default=None, max_length=255)
    enabled: bool = True
    config: dict[str, Any] = Field(default_factory=dict)


class WorkflowModuleMetaOut(BaseModel):
    key: str
    label: str
    description: str
    category: str
    config_hints: list[dict[str, str]] = Field(default_factory=list)


class WorkflowCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=1000)
    enabled: bool = True
    trigger_type: Literal["cron", "drama_hook", "webhook", "manual"] = "manual"
    crontab: str | None = Field(default=None, max_length=64)
    timezone: str = Field(default="Asia/Shanghai", max_length=64)
    hook_task_uids: list[str] = Field(default_factory=list)
    hook_require_new_files: bool = True
    on_failure: Literal["stop", "continue"] = "stop"
    steps: list[WorkflowStepConfig] = Field(min_length=1)


class WorkflowUpdateIn(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=1000)
    enabled: bool | None = None
    trigger_type: Literal["cron", "drama_hook", "webhook", "manual"] | None = None
    crontab: str | None = Field(default=None, max_length=64)
    timezone: str | None = Field(default=None, max_length=64)
    hook_task_uids: list[str] | None = None
    hook_require_new_files: bool | None = None
    on_failure: Literal["stop", "continue"] | None = None
    steps: list[WorkflowStepConfig] | None = Field(default=None, min_length=1)


class WorkflowConflictOut(BaseModel):
    code: Literal["monitor_poll_overlap", "post_actions_duplicate", "mode_override_plan"]
    severity: Literal["warning", "info"] = "warning"
    title: str
    message: str
    suggestion: str
    step_index: int | None = None
    affected_tasks: list[str] = Field(default_factory=list)
    overlapping_actions: list[str] = Field(default_factory=list)


class WorkflowConflictCheckIn(BaseModel):
    enabled: bool = True
    trigger_type: Literal["cron", "drama_hook", "webhook", "manual"] = "manual"
    crontab: str | None = Field(default=None, max_length=64)
    steps: list[WorkflowStepConfig] = Field(default_factory=list)


class WorkflowOut(BaseModel):
    id: int
    uid: str
    name: str
    description: str | None = None
    enabled: bool
    trigger_type: str
    crontab: str | None = None
    timezone: str
    hook_task_uids: list[str] = Field(default_factory=list)
    hook_require_new_files: bool
    on_failure: str
    steps: list[WorkflowStepConfig] = Field(default_factory=list)
    conflicts: list[WorkflowConflictOut] = Field(default_factory=list)
    webhook_token: str | None = None
    running: bool = False
    last_run_at: datetime | None = None
    last_status: str | None = None
    created_at: datetime
    updated_at: datetime


class WorkflowRunStepOut(_Out):
    id: int
    seq: int
    module: str
    step_name: str
    status: str
    message: str | None = None
    detail: Any = None
    started_at: datetime
    finished_at: datetime | None = None
    duration_ms: int


class WorkflowRunOut(_Out):
    id: int
    run_uid: str
    workflow_id: int
    trigger_source: str
    status: str
    summary: str | None = None
    started_at: datetime
    finished_at: datetime | None = None
    duration_ms: int


class WorkflowRunDetailOut(WorkflowRunOut):
    steps: list[WorkflowRunStepOut] = Field(default_factory=list)

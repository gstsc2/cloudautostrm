"""Single-task slot cutover API. Only confirmation accepts a signed preview."""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.services.drama_migration_contracts import CutoverPhase, CutoverVerificationSummary, ReadRoute


class SlotCutoverStatusOut(BaseModel):
    task_id: int
    task_uid: str
    read_route: ReadRoute
    phase: CutoverPhase
    route_epoch: int
    data_epoch: int
    fence_epoch: int
    binding_version: int
    active_op_id: str | None = None
    verification: CutoverVerificationSummary | None = None
    destructive_actions_allowed: bool = False


class SlotCutoverPreviewOut(SlotCutoverStatusOut):
    can_confirm: bool
    preview_digest: str
    preview_token: str | None = None
    expires_at: datetime | None = None


class _CutoverRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    task_uid: str = Field(min_length=1, max_length=64, pattern=r"^\S+$")
    expected_route_epoch: int = Field(ge=0)
    idempotency_key: str = Field(min_length=1, pattern=r"^\S+$")


class SlotCutoverConfirmIn(_CutoverRequest):
    preview_token: str = Field(min_length=1, pattern=r"^\S+$")
    expected_binding_version: int = Field(ge=0)


class SlotCutoverRollbackIn(_CutoverRequest):
    """Switch the current route back without replaying a historical preview."""


class _CutoverResult(BaseModel):
    task_id: int
    task_uid: str
    op_id: str
    status: Literal["running", "committed", "rejected", "aborted"]
    read_route: ReadRoute
    route_epoch: int
    verification: CutoverVerificationSummary | None = None
    reason: str | None = None


class SlotCutoverConfirmOut(_CutoverResult):
    action: Literal["activate"] = "activate"


class SlotCutoverRollbackOut(_CutoverResult):
    action: Literal["rollback"] = "rollback"

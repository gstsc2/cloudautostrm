"""F-038 调度与配额中心 API（挂载在 `/api/scheduler-quota`）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.net_safety import get_client_ip
from app.core.permissions import TASK_READ, TASK_WRITE
from app.db.session import get_db
from app.services import audit
from app.services import quota_scheduler as service

router = APIRouter()


class AccountQuotaOverrideIn(BaseModel):
    qps: float = Field(default=2.0, ge=0.2, le=50.0)
    concurrency: int = Field(default=2, ge=1, le=16)
    paused: bool = False


class QuotaConfigUpdateIn(BaseModel):
    paused: bool | None = None
    scheduler_paused: bool | None = None
    pause_reason: str | None = Field(default=None, max_length=200)
    global_max_concurrency: int | None = Field(default=None, ge=1, le=64)
    default_qps: float | None = Field(default=None, ge=0.2, le=50.0)
    per_account_qps: float | None = Field(default=None, ge=0.2, le=50.0)
    default_concurrency: int | None = Field(default=None, ge=1, le=16)
    per_account_max_concurrency: int | None = Field(default=None, ge=1, le=16)
    account_overrides: dict[str, AccountQuotaOverrideIn] | None = None


class SchedulerPauseIn(BaseModel):
    reason: str | None = Field(default=None, max_length=200)


@router.get("/status", dependencies=[Depends(require_permissions(TASK_READ))])
def get_status(db: Session = Depends(get_db), current: CurrentUser = Depends(get_current_user)):
    return service.get_runtime_status(db)


@router.put("/config", dependencies=[Depends(require_permissions(TASK_WRITE))])
def put_config(
    request: Request,
    payload: QuotaConfigUpdateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    data: dict[str, Any] = payload.model_dump(exclude_unset=True)
    if "account_overrides" in data and data["account_overrides"] is not None:
        data["account_overrides"] = {
            k: (v.model_dump() if hasattr(v, "model_dump") else dict(v))
            for k, v in data["account_overrides"].items()
        }
    cfg = service.save_quota_config(db, data)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="scheduler_quota.update",
        target_type="system_config",
        target_id="quota_scheduler_config",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return service.get_runtime_status(db)


@router.post("/pause", dependencies=[Depends(require_permissions(TASK_WRITE))])
def pause_scheduler(
    request: Request,
    payload: SchedulerPauseIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    reason = (payload.reason if payload else None) or "管理员手动暂停"
    service.save_quota_config(db, {"paused": True, "pause_reason": reason})
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="scheduler_quota.pause",
        target_type="system_config",
        target_id="quota_scheduler_config",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return service.get_runtime_status(db)


@router.post("/resume", dependencies=[Depends(require_permissions(TASK_WRITE))])
def resume_scheduler(
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    service.save_quota_config(db, {"paused": False, "pause_reason": ""})
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="scheduler_quota.resume",
        target_type="system_config",
        target_id="quota_scheduler_config",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return service.get_runtime_status(db)

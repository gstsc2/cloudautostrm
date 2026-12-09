"""F-037 统一运行日志中心 API（挂载在 `/api/operation-logs`）。"""

from __future__ import annotations

from datetime import datetime
import json
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.errors import not_found
from app.core.permissions import AUDIT_READ, TASK_READ, TASK_WRITE
from app.db.session import get_db
from app.models.operation_log import OperationLog
from app.services import operation_logs as service

router = APIRouter()


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class OperationLogEntryOut(_Out):
    id: int
    seq: int
    level: str
    stage: str | None = None
    message: str
    created_at: datetime


class OperationLogOut(BaseModel):
    id: int
    module: str
    module_label: str
    action: str
    target_type: str | None = None
    target_id: str | None = None
    target_name: str | None = None
    trigger: str
    status: str
    summary: str | None = None
    message: str | None = None
    detail: Any = None
    error_message: str | None = None
    duration_ms: int
    created_at: datetime
    started_at: datetime
    finished_at: datetime | None = None


class OperationLogDetailOut(OperationLogOut):
    entries: list[OperationLogEntryOut] = Field(default_factory=list)


class OperationLogModuleOptionOut(BaseModel):
    code: str
    label: str


class OperationLogListOut(BaseModel):
    total: int
    page: int
    page_size: int
    modules: list[str] = Field(default_factory=list)
    module_options: list[OperationLogModuleOptionOut] = Field(default_factory=list)
    items: list[OperationLogOut] = Field(default_factory=list)


def _to_out(row: OperationLog) -> OperationLogOut:
    detail = None
    if row.detail_json:
        try:
            detail = json.loads(row.detail_json)
        except Exception:
            detail = row.detail_json
    return OperationLogOut(
        id=row.id,
        module=row.module,
        module_label=service.OPERATION_MODULE_LABELS.get(row.module, row.module),
        action=row.action,
        target_type=row.target_type,
        target_id=row.target_id,
        target_name=row.target_name,
        trigger=row.trigger,
        status=row.status,
        summary=row.summary,
        message=row.summary,
        detail=detail,
        error_message=row.error_message,
        duration_ms=int(row.duration_ms or 0),
        created_at=row.started_at,
        started_at=row.started_at,
        finished_at=row.finished_at,
    )


@router.get("", response_model=OperationLogListOut, dependencies=[Depends(require_permissions(TASK_READ))])
def list_logs(
    module: str | None = None,
    action: str | None = None,
    status: str | None = None,
    trigger: str | None = None,
    target_id: str | None = None,
    q: str | None = None,
    hours: int | None = Query(default=None, ge=1, le=2160),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=30, ge=1, le=200),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    data = service.list_operation_logs(
        db,
        module=module,
        action=action,
        status=status,
        trigger=trigger,
        target_id=target_id,
        q=q,
        hours=hours,
        page=page,
        page_size=page_size,
    )
    module_options = service.list_operation_modules(db)
    return OperationLogListOut(
        total=data["total"],
        page=data["page"],
        page_size=data["page_size"],
        modules=[opt["code"] for opt in module_options],
        module_options=[OperationLogModuleOptionOut(**opt) for opt in module_options],
        items=[_to_out(r) for r in data["items"]],
    )


class OperationLogAckIn(BaseModel):
    until_id: int | None = Field(default=None, ge=0)


@router.get("/summary", dependencies=[Depends(require_permissions(TASK_READ))])
def get_summary(
    hours: int = Query(default=24, ge=1, le=2160),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    return service.get_operation_logs_summary(db, hours=hours)


@router.get("/running", dependencies=[Depends(require_permissions(TASK_READ))])
def get_running_operations(
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """F-076: 实时聚合正在运行的后台任务（内存心跳 / 监控整理 / 工作流 / 库内重整 / 调度器），零写库。"""
    return service.list_running_operations(db)


@router.get("/ack-state", dependencies=[Depends(require_permissions(TASK_READ))])
def get_ack_state(
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """F-074: 查询异常运行日志已读水位。"""
    from app.services import ui_ack

    return ui_ack.get_ack_state(db)


@router.post("/ack", dependencies=[Depends(require_permissions(TASK_WRITE))])
def ack_logs(
    payload: OperationLogAckIn | None = None,
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """F-074: 推进异常运行日志已读水位（省略 until_id 时自动取当前最大失败日志 id）。"""
    from app.api.routes.overview import clear_overview_cache
    from app.services import ui_ack

    until_id = payload.until_id if payload is not None else None
    result = ui_ack.ack_until(db, until_id=until_id)
    db.commit()
    clear_overview_cache()
    return result


@router.get("/{log_id:int}", response_model=OperationLogDetailOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_log_detail(
    log_id: int,
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    row = db.get(OperationLog, log_id)
    if row is None:
        raise not_found("OPERATION_LOG_NOT_FOUND", "运行日志不存在")
    base = _to_out(row)
    return OperationLogDetailOut(
        **base.model_dump(),
        entries=[OperationLogEntryOut.model_validate(e) for e in (row.entries or [])],
    )


@router.delete("/purge", dependencies=[Depends(require_permissions(TASK_WRITE))])
def purge_logs(
    retention_days: int = Query(default=30, ge=1, le=3650),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    deleted = service.purge_operation_logs(db, retention_days=retention_days)
    db.commit()
    return {"ok": True, "deleted": deleted, "retention_days": retention_days}

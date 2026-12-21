from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.core.deps import require_permissions
from app.core.permissions import AUDIT_READ
from app.db.session import get_db
from app.models.audit_log import AuditLog
from app.schemas.audit_log import AuditLogDetailOut, AuditLogItemOut, AuditLogListOut, AuditOutcome
from app.services import audit as audit_service


router = APIRouter()


def _item(row: AuditLog, has_detail: bool, outcome: AuditOutcome) -> AuditLogItemOut:
    target_name, summary = audit_service.display_fields(row)
    return AuditLogItemOut(
        id=row.id,
        created_at=row.created_at,
        actor_type=row.actor_type,
        actor_user_id=row.actor_user_id,
        actor_username=row.actor_username,
        source=row.source,
        source_label=audit_service.source_label(row.source),
        category=row.category,
        category_label=audit_service.category_label(row.category),
        action=row.action,
        action_label=audit_service.action_label(row.action),
        target_type=row.target_type,
        target_id=row.target_id,
        target_name=target_name,
        summary=summary,
        ip=row.ip,
        success=bool(row.success),
        outcome=outcome,
        error_message=audit_service.scrub_history(row.error_message),
        has_detail=has_detail,
    )


@router.get("", response_model=AuditLogListOut, dependencies=[Depends(require_permissions(AUDIT_READ))])
def get_audit_logs(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=200),
    q: str | None = None,
    action: str | None = None,
    category: str | None = None,
    source: str | None = None,
    success: bool | None = None,
    outcome: AuditOutcome | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    db: Session = Depends(get_db),
):
    rows, total = audit_service.query_audit_logs(
        db,
        page=page,
        page_size=page_size,
        q=q,
        action=action,
        category=category,
        source=source,
        success=success,
        outcome=outcome,
        target_type=target_type,
        target_id=target_id,
    )
    items = [_item(row, has_detail, result) for row, has_detail, result in rows]
    return AuditLogListOut(page=page, page_size=page_size, total=total, items=items)


@router.get("/actions", dependencies=[Depends(require_permissions(AUDIT_READ))])
def get_audit_action_registry():
    """返回 action/category/source 注册表，供前端过滤与中文展示。"""
    return audit_service.action_registry()


@router.get("/{log_id}", response_model=AuditLogDetailOut, dependencies=[Depends(require_permissions(AUDIT_READ))])
def get_audit_log_detail(log_id: int, db: Session = Depends(get_db)):
    entry = audit_service.audit_log_detail(db, log_id)
    if entry is None:
        raise HTTPException(status_code=404, detail="审计日志不存在")
    row, outcome = entry
    item = _item(row, bool(row.detail), outcome)
    return AuditLogDetailOut(**item.model_dump(), detail=audit_service.scrub_history(row.detail))

"""v2.29.0 AI 智能体（Agent）REST API 路由（挂载 `/api/ai-agent`）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.errors import bad_request
from app.core.permissions import TASK_READ, TASK_WRITE
from app.db.session import get_db
from app.schemas.ai_agent import (
    AgentApprovalRejectIn,
    AgentChatIn,
    AgentSessionCreateIn,
    AgentSettingsTestIn,
    AgentSettingsUpdateIn,
)
from app.services import audit
from app.services.ai_agent import (
    approve_action,
    create_session,
    delete_session,
    get_session_detail,
    list_sessions,
    list_tool_catalog,
    load_agent_config,
    reject_action,
    save_agent_config,
    send_chat_message,
    test_agent_connection,
)

router = APIRouter()


@router.get("/settings", dependencies=[Depends(require_permissions(TASK_READ))])
def get_agent_settings(db: Session = Depends(get_db)) -> dict[str, Any]:
    return load_agent_config(db).describe()


@router.put("/settings", dependencies=[Depends(require_permissions(TASK_WRITE))])
def put_agent_settings(
    payload: AgentSettingsUpdateIn,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    try:
        cfg = save_agent_config(
            db,
            payload.model_dump(exclude_unset=True),
            updated_by=str(getattr(current.user, "username", "") or ""),
        )
    except ValueError as exc:
        raise bad_request("AI_AGENT_CONFIG_INVALID", str(exc))
    audit.write_audit_log(
        db,
        actor_user_id=int(current.user.id),
        action="ai_agent.settings_update",
        target_type="system_config",
        target_id="ai_agent_settings",
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return cfg.describe()


@router.post("/settings/test", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_agent_settings_test(
    payload: AgentSettingsTestIn | None = None,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    try:
        override = payload.model_dump(exclude_unset=True) if payload is not None else None
        return test_agent_connection(db, override=override)
    except ValueError as exc:
        raise bad_request("AI_AGENT_CONFIG_INVALID", str(exc))


@router.get("/tools", dependencies=[Depends(require_permissions(TASK_READ))])
def get_agent_tools(current: CurrentUser = Depends(get_current_user)) -> dict[str, Any]:
    items = list_tool_catalog(current)
    return {"total": len(items), "items": items}


@router.get("/sessions", dependencies=[Depends(require_permissions(TASK_READ))])
def get_agent_sessions(
    limit: int = Query(default=40, ge=1, le=100),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    items = list_sessions(db, current, limit=limit)
    return {"total": len(items), "items": items}


@router.post("/sessions", dependencies=[Depends(require_permissions(TASK_READ))])
def post_agent_session(
    payload: AgentSessionCreateIn | None = None,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    title = payload.title if payload is not None else None
    return create_session(db, current, title=title)


@router.get("/sessions/{session_id:int}", dependencies=[Depends(require_permissions(TASK_READ))])
def get_agent_session(
    session_id: int,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return get_session_detail(db, current, session_id)


@router.delete("/sessions/{session_id:int}", dependencies=[Depends(require_permissions(TASK_READ))])
def delete_agent_session(
    session_id: int,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return delete_session(db, current, session_id)


@router.post("/sessions/{session_id:int}/chat", dependencies=[Depends(require_permissions(TASK_READ))])
def post_agent_chat(
    session_id: int,
    payload: AgentChatIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return send_chat_message(db, current, session_id=session_id, content=payload.content)


@router.post("/approvals/{approval_id:int}/approve", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_agent_approval_approve(
    approval_id: int,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return approve_action(
        db,
        current,
        approval_id=approval_id,
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )


@router.post("/approvals/{approval_id:int}/reject", dependencies=[Depends(require_permissions(TASK_READ))])
def post_agent_approval_reject(
    approval_id: int,
    request: Request,
    payload: AgentApprovalRejectIn | None = None,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    reason = payload.reason if payload is not None else None
    return reject_action(
        db,
        current,
        approval_id=approval_id,
        reason=reason,
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )

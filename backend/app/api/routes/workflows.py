"""工作流编排引擎 REST API（挂载在 `/api/workflows`）。"""

from __future__ import annotations

import hmac
import json
import secrets
from typing import Any
import uuid

from fastapi import APIRouter, Body, Depends, Header, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.net_safety import get_client_ip
from app.core.errors import bad_request, forbidden, not_found, unauthorized
from app.core.permissions import TASK_READ, TASK_RUN, TASK_WRITE
from app.db.session import get_db
from app.models.workflow import Workflow, WorkflowRun
from app.schemas.media_post import mask_token
from app.schemas.workflows import (
    WorkflowConflictCheckIn,
    WorkflowConflictOut,
    WorkflowCreateIn,
    WorkflowModuleMetaOut,
    WorkflowOut,
    WorkflowRunDetailOut,
    WorkflowRunOut,
    WorkflowRunStepOut,
    WorkflowStepConfig,
    WorkflowUpdateIn,
)
from app.services import audit
from app.services.workflows import engine, modules

router = APIRouter()


def _reload_cron_safe() -> None:
    try:
        from app.extensions.runtime.task_scheduler import task_scheduler_manager

        if task_scheduler_manager.scheduler is not None:
            engine.apply_workflow_cron_jobs(task_scheduler_manager.scheduler)
    except Exception:
        pass


def _audit(db: Session, current: CurrentUser, request: Request, *, action: str, target_id: str) -> None:
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action=action,
        target_type="workflow",
        target_id=target_id,
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )


def _to_out(row: Workflow, *, db: Session | None = None) -> WorkflowOut:
    raw_steps = engine.parse_steps(row)
    steps: list[WorkflowStepConfig] = []
    for s in raw_steps:
        if isinstance(s, dict) and s.get("module"):
            steps.append(
                WorkflowStepConfig(
                    module=str(s["module"]),
                    name=s.get("name"),
                    enabled=bool(s.get("enabled", True)),
                    config=s.get("config") if isinstance(s.get("config"), dict) else {},
                )
            )
    conflicts_raw: list[dict[str, Any]] = []
    if db is not None and bool(row.enabled):
        conflicts_raw = engine.detect_workflow_conflicts(
            db,
            enabled=True,
            trigger_type=row.trigger_type,
            crontab=row.crontab,
            steps=raw_steps,
        )
    return WorkflowOut(
        id=row.id,
        uid=row.uid,
        name=row.name,
        description=row.description,
        enabled=bool(row.enabled),
        trigger_type=row.trigger_type,
        crontab=row.crontab,
        timezone=row.timezone,
        hook_task_uids=engine.parse_hook_task_uids(row),
        hook_require_new_files=bool(row.hook_require_new_files),
        on_failure=row.on_failure,
        steps=steps,
        conflicts=[WorkflowConflictOut(**c) for c in conflicts_raw],
        webhook_token=mask_token(row.webhook_token),
        running=engine.is_workflow_running(row.id, db=db),
        last_run_at=row.last_run_at,
        last_status=row.last_status,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _run_detail_out(run: WorkflowRun) -> WorkflowRunDetailOut:
    step_outs: list[WorkflowRunStepOut] = []
    for st in run.steps or []:
        detail = None
        if st.detail_json:
            try:
                detail = json.loads(st.detail_json)
            except Exception:
                detail = st.detail_json
        step_outs.append(
            WorkflowRunStepOut(
                id=st.id,
                seq=st.seq,
                module=st.module,
                step_name=st.step_name,
                status=st.status,
                message=st.message,
                detail=detail,
                started_at=st.started_at,
                finished_at=st.finished_at,
                duration_ms=int(st.duration_ms or 0),
            )
        )
    return WorkflowRunDetailOut(
        id=run.id,
        run_uid=run.run_uid,
        workflow_id=run.workflow_id,
        trigger_source=run.trigger_source,
        status=run.status,
        summary=run.summary,
        started_at=run.started_at,
        finished_at=run.finished_at,
        duration_ms=int(run.duration_ms or 0),
        steps=step_outs,
    )


@router.get("/modules", response_model=list[WorkflowModuleMetaOut], dependencies=[Depends(require_permissions(TASK_READ))])
def get_modules(current: CurrentUser = Depends(get_current_user)):
    return [WorkflowModuleMetaOut(**m) for m in modules.list_workflow_modules()]


@router.post("/check-conflicts", response_model=list[WorkflowConflictOut], dependencies=[Depends(require_permissions(TASK_READ))])
def check_workflow_conflicts(
    payload: WorkflowConflictCheckIn,
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """v2.38.1: 预检工作流草稿与监控整理主链路之间的冲突与重复动作风险（O-4: 同步执行步骤参数校验）。"""
    _ = current
    steps_data = [s.model_dump() for s in payload.steps]
    engine.validate_workflow_steps(steps_data)
    conflicts = engine.detect_workflow_conflicts(
        db,
        enabled=bool(payload.enabled),
        trigger_type=payload.trigger_type,
        crontab=payload.crontab,
        steps=steps_data,
        include_disabled=True,
    )
    return [WorkflowConflictOut(**c) for c in conflicts]


@router.get("", response_model=list[WorkflowOut], dependencies=[Depends(require_permissions(TASK_READ))])
def list_workflows(db: Session = Depends(get_db), current: CurrentUser = Depends(get_current_user)):
    rows = db.scalars(select(Workflow).order_by(Workflow.id.desc())).all()
    return [_to_out(r, db=db) for r in rows]


@router.post("", response_model=WorkflowOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def create_workflow(
    request: Request,
    payload: WorkflowCreateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    steps_data = [s.model_dump() for s in payload.steps]
    engine.validate_workflow_spec(
        trigger_type=payload.trigger_type,
        crontab=payload.crontab,
        timezone_name=payload.timezone,
        on_failure=payload.on_failure,
        steps=steps_data,
    )
    row = Workflow(
        uid=uuid.uuid4().hex,
        name=payload.name.strip(),
        description=(payload.description or "").strip() or None,
        enabled=bool(payload.enabled),
        trigger_type=payload.trigger_type,
        crontab=(payload.crontab or "").strip() or None,
        timezone=payload.timezone.strip() or "Asia/Shanghai",
        hook_task_uids_json=json.dumps(payload.hook_task_uids, ensure_ascii=False) if payload.hook_task_uids else None,
        hook_require_new_files=bool(payload.hook_require_new_files),
        on_failure=payload.on_failure,
        steps_json=json.dumps(steps_data, ensure_ascii=False),
        webhook_token=secrets.token_urlsafe(24) if payload.trigger_type == "webhook" else None,
    )
    db.add(row)
    db.flush()
    _audit(db, current, request, action="workflow.create", target_id=str(row.id))
    db.commit()
    db.refresh(row)
    _reload_cron_safe()
    return _to_out(row, db=db)


@router.get("/{workflow_id:int}", response_model=WorkflowOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_workflow(workflow_id: int, db: Session = Depends(get_db), current: CurrentUser = Depends(get_current_user)):
    row = db.get(Workflow, workflow_id)
    if row is None:
        raise not_found("WORKFLOW_NOT_FOUND", "工作流不存在")
    return _to_out(row, db=db)


@router.put("/{workflow_id:int}", response_model=WorkflowOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def update_workflow(
    workflow_id: int,
    request: Request,
    payload: WorkflowUpdateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = db.get(Workflow, workflow_id)
    if row is None:
        raise not_found("WORKFLOW_NOT_FOUND", "工作流不存在")

    next_trigger = payload.trigger_type if payload.trigger_type is not None else row.trigger_type
    next_cron = payload.crontab if payload.crontab is not None else row.crontab
    next_tz = payload.timezone if payload.timezone is not None else row.timezone
    next_fail = payload.on_failure if payload.on_failure is not None else row.on_failure
    next_steps = [s.model_dump() for s in payload.steps] if payload.steps is not None else engine.parse_steps(row)

    engine.validate_workflow_spec(
        trigger_type=next_trigger,
        crontab=next_cron,
        timezone_name=next_tz,
        on_failure=next_fail,
        steps=next_steps,
    )

    if payload.name is not None:
        row.name = payload.name.strip()
    if payload.description is not None:
        row.description = payload.description.strip() or None
    if payload.enabled is not None:
        row.enabled = bool(payload.enabled)
    row.trigger_type = next_trigger
    row.crontab = (next_cron or "").strip() or None
    row.timezone = (next_tz or "Asia/Shanghai").strip() or "Asia/Shanghai"
    if payload.hook_task_uids is not None:
        row.hook_task_uids_json = json.dumps(payload.hook_task_uids, ensure_ascii=False) if payload.hook_task_uids else None
    if payload.hook_require_new_files is not None:
        row.hook_require_new_files = bool(payload.hook_require_new_files)
    row.on_failure = next_fail
    row.steps_json = json.dumps(next_steps, ensure_ascii=False)
    if row.trigger_type == "webhook" and not row.webhook_token:
        row.webhook_token = secrets.token_urlsafe(24)

    _audit(db, current, request, action="workflow.update", target_id=str(workflow_id))
    db.commit()
    db.refresh(row)
    _reload_cron_safe()
    return _to_out(row, db=db)


@router.delete("/{workflow_id:int}", dependencies=[Depends(require_permissions(TASK_WRITE))])
def delete_workflow(
    workflow_id: int,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = db.get(Workflow, workflow_id)
    if row is None:
        raise not_found("WORKFLOW_NOT_FOUND", "工作流不存在")
    db.delete(row)
    _audit(db, current, request, action="workflow.delete", target_id=str(workflow_id))
    db.commit()
    _reload_cron_safe()
    return {"ok": True}


@router.post("/{workflow_id:int}/clone", response_model=WorkflowOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def clone_workflow(
    workflow_id: int,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """v2.9.0: 一键克隆工作流（默认停用并生成新 uid 与独立 webhook_token）。"""
    orig = db.get(Workflow, workflow_id)
    if orig is None:
        raise not_found("WORKFLOW_NOT_FOUND", "工作流不存在")
    cloned = Workflow(
        uid=uuid.uuid4().hex,
        name=f"{orig.name} - 副本",
        description=orig.description,
        enabled=False,
        trigger_type=orig.trigger_type,
        crontab=orig.crontab,
        timezone=orig.timezone,
        hook_task_uids_json=orig.hook_task_uids_json,
        hook_require_new_files=bool(orig.hook_require_new_files),
        on_failure=orig.on_failure,
        steps_json=orig.steps_json,
        webhook_token=secrets.token_urlsafe(24) if orig.trigger_type == "webhook" else None,
    )
    db.add(cloned)
    db.flush()
    _audit(db, current, request, action="workflow.clone", target_id=str(cloned.id))
    db.commit()
    db.refresh(cloned)
    return _to_out(cloned, db=db)


@router.post("/{workflow_id:int}/rotate-token", dependencies=[Depends(require_permissions(TASK_WRITE))])
def rotate_webhook_token(
    workflow_id: int,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """生成或轮换工作流 Webhook 密钥（仅此响应返回一次明文）。"""
    row = db.get(Workflow, workflow_id)
    if row is None:
        raise not_found("WORKFLOW_NOT_FOUND", "工作流不存在")
    new_token = secrets.token_urlsafe(24)
    row.webhook_token = new_token
    _audit(db, current, request, action="workflow.rotate_token", target_id=str(workflow_id))
    db.commit()
    return {
        "ok": True,
        "uid": row.uid,
        "webhook_token": new_token,
        "webhook_path": f"/api/workflows/webhook/{row.uid}",
    }


@router.post("/{workflow_id:int}/run", response_model=WorkflowRunDetailOut, dependencies=[Depends(require_permissions(TASK_RUN))])
def run_workflow_now(
    workflow_id: int,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = db.get(Workflow, workflow_id)
    if row is None:
        raise not_found("WORKFLOW_NOT_FOUND", "工作流不存在")
    run = engine.run_workflow(db, row, trigger_source="manual")
    _audit(db, current, request, action="workflow.run", target_id=str(workflow_id))
    db.commit()
    db.refresh(run)
    return _run_detail_out(run)


@router.post("/{workflow_id:int}/stop", dependencies=[Depends(require_permissions(TASK_RUN))])
def stop_workflow_now(
    workflow_id: int,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = db.get(Workflow, workflow_id)
    if row is None:
        raise not_found("WORKFLOW_NOT_FOUND", "工作流不存在")
    stopped = engine.request_stop_workflow(workflow_id)
    if stopped:
        _audit(db, current, request, action="workflow.stop", target_id=str(workflow_id))
        db.commit()
    return {"ok": True, "stopped": stopped}


@router.get("/{workflow_id:int}/runs", response_model=list[WorkflowRunOut], dependencies=[Depends(require_permissions(TASK_READ))])
def list_workflow_runs(
    workflow_id: int,
    limit: int = Query(default=30, ge=1, le=200),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    row = db.get(Workflow, workflow_id)
    if row is None:
        raise not_found("WORKFLOW_NOT_FOUND", "工作流不存在")
    runs = db.scalars(
        select(WorkflowRun)
        .where(WorkflowRun.workflow_id == workflow_id)
        .order_by(WorkflowRun.id.desc())
        .limit(max(1, min(limit, 200)))
    ).all()
    return [WorkflowRunOut.model_validate(r) for r in runs]


@router.get("/runs/{run_id:int}", response_model=WorkflowRunDetailOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_workflow_run_detail(
    run_id: int,
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    run = db.get(WorkflowRun, run_id)
    if run is None:
        raise not_found("WORKFLOW_RUN_NOT_FOUND", "工作流执行记录不存在")
    return _run_detail_out(run)


@router.post("/webhook/{uid}", response_model=WorkflowRunDetailOut)
def trigger_workflow_webhook(
    uid: str,
    payload: dict[str, Any] | None = Body(default=None),
    token: str | None = Query(default=None),
    x_workflow_token: str | None = Header(default=None, alias="X-Workflow-Token"),
    db: Session = Depends(get_db),
):
    """外部 Webhook 触发工作流（强制校验 `X-Workflow-Token` 或 `?token=`，恒定时间比对）。"""
    wf = db.scalars(select(Workflow).where(Workflow.uid == str(uid).strip())).first()
    if wf is None:
        raise not_found("WORKFLOW_NOT_FOUND", "工作流不存在")
    if not wf.enabled:
        raise bad_request("WORKFLOW_DISABLED", "工作流已禁用")
    if wf.trigger_type != "webhook":
        raise bad_request("WORKFLOW_NOT_WEBHOOK", "该工作流未配置为 Webhook 触发模式")
    expected = str(wf.webhook_token or "").strip()
    provided = str(x_workflow_token or token or ((payload or {}).get("token") if isinstance(payload, dict) else "") or "").strip()
    if not provided:
        raise unauthorized("WORKFLOW_WEBHOOK_UNAUTHORIZED", "缺少 Webhook 密钥")
    if not expected or not hmac.compare_digest(provided, expected):
        raise forbidden("WORKFLOW_WEBHOOK_FORBIDDEN", "Webhook 密钥无效")

    init_ctx: dict[str, Any] = {}
    if isinstance(payload, dict) and isinstance(payload.get("paths"), list):
        init_ctx["changed_dirs"] = [str(p).strip() for p in payload["paths"] if str(p).strip()]
    run = engine.run_workflow(db, wf, trigger_source="webhook", initial_context=init_ctx)
    db.commit()
    db.refresh(run)
    return _run_detail_out(run)

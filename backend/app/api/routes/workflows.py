from fastapi import APIRouter, Depends, Query, Request

from app.core.deps import CurrentUser, get_current_user_scoped, require_permissions_scoped
from app.core.net_safety import get_client_ip
from app.core.permissions import TASK_READ, TASK_RUN, TASK_WRITE
from app.schemas.workflow import (
    PRESETS,
    WorkflowCreate,
    WorkflowDefinitionOut,
    WorkflowFromPreset,
    WorkflowListOut,
    WorkflowPresetOut,
    WorkflowRunOut,
    WorkflowStarted,
    WorkflowStepTrialIn,
    WorkflowStepTrialOut,
    WorkflowToggle,
    WorkflowUpdate,
)
from app.services import workflow_engine

router = APIRouter()
_read = Depends(require_permissions_scoped(TASK_READ))
_write = Depends(require_permissions_scoped(TASK_WRITE))
_run = Depends(require_permissions_scoped(TASK_RUN))


@router.get("", dependencies=[_read])
def workflows() -> WorkflowListOut:
    return WorkflowListOut(items=workflow_engine.list_workflows(), presets=list(PRESETS))


@router.get("/presets", dependencies=[_read])
def presets() -> list[WorkflowPresetOut]:
    return list(PRESETS)


@router.post("", dependencies=[_write])
def create_workflow(
    payload: WorkflowCreate, request: Request, current: CurrentUser = Depends(get_current_user_scoped),
) -> WorkflowDefinitionOut:
    return workflow_engine.save_workflow(payload, actor=current.user, ip=get_client_ip(request))


@router.post("/from-preset", dependencies=[_write])
def from_preset(
    payload: WorkflowFromPreset, request: Request, current: CurrentUser = Depends(get_current_user_scoped),
) -> WorkflowDefinitionOut:
    return workflow_engine.create_from_preset(payload, actor=current.user, ip=get_client_ip(request))


@router.post("/trial-step", dependencies=[_run])
def trial_step(payload: WorkflowStepTrialIn, current: CurrentUser = Depends(get_current_user_scoped)) -> dict:
    return workflow_engine.start_trial_step(payload, current.user.id)


@router.get("/trial-step/{job_id}", dependencies=[_read])
def trial_step_result(job_id: str, current: CurrentUser = Depends(get_current_user_scoped)) -> WorkflowStepTrialOut:
    return workflow_engine.get_trial_step(job_id, current.user.id)


@router.post("/trial-step/{job_id}/cancel", dependencies=[_run])
def cancel_trial_step(job_id: str, current: CurrentUser = Depends(get_current_user_scoped)) -> dict:
    return workflow_engine.cancel_trial_step(job_id, current.user.id)


@router.put("/{workflow_id}", dependencies=[_write])
def update_workflow(
    workflow_id: int, payload: WorkflowUpdate, request: Request, current: CurrentUser = Depends(get_current_user_scoped),
) -> WorkflowDefinitionOut:
    return workflow_engine.save_workflow(payload, workflow_id, actor=current.user, ip=get_client_ip(request))


@router.patch("/{workflow_id}/toggle", dependencies=[_write])
def toggle_workflow(
    workflow_id: int, payload: WorkflowToggle, request: Request, current: CurrentUser = Depends(get_current_user_scoped),
) -> WorkflowDefinitionOut:
    return workflow_engine.save_workflow(
        WorkflowUpdate(enabled=payload.enabled), workflow_id, actor=current.user, ip=get_client_ip(request),
    )


@router.delete("/{workflow_id}", dependencies=[_write])
def delete_workflow(
    workflow_id: int, request: Request, current: CurrentUser = Depends(get_current_user_scoped),
) -> dict[str, bool]:
    return workflow_engine.delete_workflow(workflow_id, actor=current.user, ip=get_client_ip(request))


@router.post("/{workflow_id}/run", dependencies=[_run])
def run_workflow(
    workflow_id: int,
    current: CurrentUser = Depends(get_current_user_scoped),
) -> WorkflowStarted:
    return workflow_engine.run_workflow(workflow_id)


@router.post("/runs/{run_id}/cancel", dependencies=[_run])
def cancel_workflow_run(run_id: int) -> dict:
    return workflow_engine.cancel_workflow_run(run_id)


@router.get("/runs", dependencies=[_read])
def workflow_runs(workflow_id: int | None = None, limit: int = Query(30, ge=1, le=100)) -> list[WorkflowRunOut]:
    return workflow_engine.list_runs(workflow_id, limit)


@router.get("/runs/{run_id}", dependencies=[_read])
def workflow_run(run_id: int) -> WorkflowRunOut:
    return workflow_engine.get_run(run_id)

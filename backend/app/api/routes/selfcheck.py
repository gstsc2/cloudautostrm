"""T5: 一键全量自检 REST API（挂载于 `/api/selfcheck`）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Query
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.errors import not_found
from app.core.permissions import TASK_READ, TASK_WRITE
from app.services.selfcheck import (
    get_selfcheck_job,
    list_selfcheck_jobs,
    render_selfcheck_markdown,
    start_selfcheck_job,
)

router = APIRouter()


class SelfcheckRunIn(BaseModel):
    include_drive_scan: bool = False
    include_api_smoke: bool = True
    include_static: bool = True
    timeout_seconds: float = Field(default=180.0, ge=10.0, le=300.0)


@router.post("/run", status_code=202, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_selfcheck_run(
    payload: SelfcheckRunIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
) -> dict[str, Any]:
    """T5: 启动一键全量只读体检，立即返回 HTTP 202 + job_id。"""
    body = payload or SelfcheckRunIn()
    return start_selfcheck_job(
        include_drive_scan=body.include_drive_scan,
        include_api_smoke=body.include_api_smoke,
        include_static=body.include_static,
        timeout_seconds=body.timeout_seconds,
    )


@router.get("/jobs", dependencies=[Depends(require_permissions(TASK_READ))])
def get_selfcheck_jobs(
    limit: int = Query(default=10, ge=1, le=50),
    current: CurrentUser = Depends(get_current_user),
) -> dict[str, Any]:
    """查询近期自检任务列表。"""
    return {"items": list_selfcheck_jobs(limit=limit)}


@router.get("/jobs/{job_id}", dependencies=[Depends(require_permissions(TASK_READ))])
def get_selfcheck_job_detail(
    job_id: str,
    current: CurrentUser = Depends(get_current_user),
) -> dict[str, Any]:
    """轮询指定自检任务的进度、各项结果与建议修复项。"""
    job = get_selfcheck_job(job_id)
    if job is None:
        raise not_found("SELFCHECK_JOB_NOT_FOUND", f"自检任务 {job_id} 不存在或已过期")
    return job


@router.get("/report/{job_id}.md", dependencies=[Depends(require_permissions(TASK_READ))])
def download_selfcheck_report(
    job_id: str,
    current: CurrentUser = Depends(get_current_user),
):
    """下载 Markdown 格式的全量自检报告。"""
    job = get_selfcheck_job(job_id)
    if job is None:
        raise not_found("SELFCHECK_JOB_NOT_FOUND", f"自检任务 {job_id} 不存在或已过期")
    md = render_selfcheck_markdown(job)
    return PlainTextResponse(
        content=md,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="cloudautostrm-selfcheck-{job_id}.md"'},
    )

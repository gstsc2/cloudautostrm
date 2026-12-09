"""F-072: 媒体库健康周报 REST API（挂载于 `/api/library-health`）。"""

from __future__ import annotations

from datetime import datetime, timezone
import json

from fastapi import APIRouter, Body, Depends, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.core.deps import (
    CurrentUser,
    get_current_user,
    get_current_user_scoped,
    require_permissions,
    require_permissions_scoped,
)
from app.core.net_safety import get_client_ip
from app.core.errors import not_found
from app.core.permissions import TASK_READ, TASK_WRITE
from app.db.session import get_db, session_scope
from app.services import audit, library_health as health_service, mediainfo_sync as mediainfo_sync_service

router = APIRouter()


class LibraryHealthScanIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    root: str = Field(default="/", min_length=1, max_length=512)
    send_notify: bool = False


class LibraryMediainfoSyncIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    root: str = Field(default="/", min_length=1, max_length=512)
    overwrite: bool = False
    probe_missing: bool = False
    max_probe: int = Field(default=15, ge=1, le=30)
    rescan_health: bool = True
    dry_run: bool = False


@router.get("/latest", dependencies=[Depends(require_permissions(TASK_READ))])
def get_library_health_latest(
    trend_limit: int = Query(8, ge=1, le=30),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """获取最近一次媒体库健康报告（五类计数、样本及最近 8 周趋势）。"""
    return health_service.get_latest_library_health_report(db, trend_limit=trend_limit)


@router.post("/scan", status_code=202, dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_library_health_scan(
    request: Request,
    payload: LibraryHealthScanIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """触发一次只读媒体库健康后台扫描（立即 202 返回 job_id，进度走 task_heartbeat）。"""
    body = payload or LibraryHealthScanIn()
    root_matched_rows = health_service.validate_library_health_root(db, root=body.root)
    queued = health_service.start_library_health_scan_job(
        root=body.root,
        send_notify=bool(body.send_notify),
    )
    queued["root_matched_rows"] = root_matched_rows
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="library_health.scan",
        target_type="library_health",
        target_id=str(queued.get("job_id") or ""),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
        detail=f"root={body.root} root_matched_rows={root_matched_rows}",
    )
    db.commit()
    return JSONResponse(status_code=202, content=queued)


@router.get("/jobs/{job_id}", dependencies=[Depends(require_permissions(TASK_READ))])
def get_library_health_job(
    job_id: str,
    current: CurrentUser = Depends(get_current_user),
):
    """查询指定媒体库健康扫描任务进度与结果。"""
    job = health_service.get_library_health_job(job_id)
    if job is None:
        raise not_found("LIBRARY_HEALTH_JOB_NOT_FOUND", f"库健康扫描任务 {job_id} 不存在或已过期")
    return job


@router.get("/export", dependencies=[Depends(require_permissions(TASK_READ))])
def export_library_health_report(
    format: str = Query("csv", pattern="^(csv|json)$"),
    root: str = Query("/", min_length=1, max_length=512),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    """导出全量媒体库健康明细（CSV UTF-8 BOM / JSON 附件下载）。"""
    csv_text, meta = health_service.export_library_health_csv(db, root=root)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    if format == "json":
        body = json.dumps(meta, ensure_ascii=False, indent=2)
        return Response(
            content=body.encode("utf-8"),
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="library-health-{stamp}.json"'},
        )
    return Response(
        content=csv_text.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="library-health-{stamp}.csv"'},
    )


@router.post("/sync-mediainfo", dependencies=[Depends(require_permissions_scoped(TASK_WRITE))])
def post_library_health_sync_mediainfo(
    request: Request,
    payload: LibraryMediainfoSyncIn | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user_scoped),
):
    """v2.37.13 / v2.60.3: 从已启用的 Emby/Jellyfin 媒体库一键同步/补齐 *-mediainfo.json（长 I/O 零长 DB 会话）。"""
    body = payload or LibraryMediainfoSyncIn()
    res = mediainfo_sync_service.sync_mediainfo_from_emby(
        None,
        root=body.root,
        overwrite=bool(body.overwrite),
        probe_missing=bool(body.probe_missing),
        max_probe=int(body.max_probe),
        rescan_health=bool(body.rescan_health),
        dry_run=bool(body.dry_run),
        trigger="manual",
    )
    if not body.dry_run:
        with session_scope() as db:
            audit.write_audit_log(
                db,
                actor_user_id=current.user.id,
                action="library_health.sync_mediainfo",
                target_type="library_health",
                target_id=str(body.root),
                ip=get_client_ip(request),
                user_agent=request.headers.get("user-agent"),
                success=bool(res.get("ok")),
                detail=str(res.get("message") or "")[:200],
            )
    return res

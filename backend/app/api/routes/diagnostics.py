"""诊断模式与一键诊断包 API（挂载在 `/api/diagnostics`）。"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.net_safety import get_client_ip
from app.core.permissions import AUDIT_READ, USER_WRITE
from app.db.session import get_db
from app.services import audit
from app.services import diagnostics as service

router = APIRouter()


class DiagnosticModeIn(BaseModel):
    enabled: bool


@router.get("/status", dependencies=[Depends(require_permissions(AUDIT_READ))])
def get_diagnostics_status(
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return service.get_diagnostic_status(db)


@router.put("/mode", dependencies=[Depends(require_permissions(USER_WRITE))])
def update_diagnostics_mode(
    request: Request,
    payload: DiagnosticModeIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    res = service.set_diagnostic_mode(db, enabled=payload.enabled)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="diagnostics.mode",
        target_type="system",
        target_id="diagnostic_mode",
        detail=json.dumps({"enabled": bool(payload.enabled)}, ensure_ascii=False),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return res


@router.get("/bundle", dependencies=[Depends(require_permissions(USER_WRITE))])
def download_diagnostics_bundle(
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> FileResponse:
    tmp_path, filename, size_bytes = service.build_diagnostic_bundle_file(db)
    try:
        audit.write_audit_log(
            db,
            actor_user_id=current.user.id,
            action="diagnostics.bundle_download",
            target_type="system",
            target_id=filename,
            detail=json.dumps({"bytes": size_bytes}, ensure_ascii=False),
            ip=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
            success=True,
        )
        db.commit()
    except Exception:
        service.cleanup_temp_bundle_file(tmp_path)
        raise
    return FileResponse(
        path=str(tmp_path),
        filename=filename,
        media_type="application/zip",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        },
        background=BackgroundTask(service.cleanup_temp_bundle_file, tmp_path),
    )


@router.post("/clear-logs", dependencies=[Depends(require_permissions(USER_WRITE))])
def post_clear_diagnostics_logs(
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    res = service.clear_diagnostic_logs(db)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="diagnostics.clear_logs",
        target_type="system",
        target_id="diagnostic_logs",
        detail=json.dumps(
            {"deleted_files": res["deleted_files"], "freed_bytes": res["freed_bytes"]},
            ensure_ascii=False,
        ),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return res

"""诊断模式与一键诊断包 API（挂载在 `/api/diagnostics`）。"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from app.core.deps import (
    CurrentUser,
    get_current_user,
    get_current_user_scoped,
    require_permissions,
    require_permissions_scoped,
)
from app.core.net_safety import get_client_ip
from app.core.permissions import AUDIT_READ, USER_WRITE
from app.db.session import get_db, session_scope
from app.services import audit
from app.services import diagnostics as service

router = APIRouter()


class DiagnosticModeIn(BaseModel):
    enabled: bool


@router.get("/status", dependencies=[Depends(require_permissions_scoped(AUDIT_READ))])
def get_diagnostics_status(
    request: Request,
    current: CurrentUser = Depends(get_current_user_scoped),
) -> dict[str, Any]:
    overrides = getattr(getattr(request, "app", None), "dependency_overrides", None) or {}
    db_override = overrides.get(get_db)
    if callable(db_override):
        from app.services.lsdir_engine.profiles import snapshot_active_protocol_overrides
        from app.services.strm_v2.publisher import get_strm_v2_diagnostics

        raw = db_override()
        if hasattr(raw, "__next__"):
            override_db = next(raw)
            try:
                persisted = service._read_persisted_enabled(override_db)
                strm_v2 = get_strm_v2_diagnostics(override_db)
                active_overrides = snapshot_active_protocol_overrides(override_db)
            finally:
                raw.close()
        else:
            persisted = service._read_persisted_enabled(raw)
            strm_v2 = get_strm_v2_diagnostics(raw)
            active_overrides = snapshot_active_protocol_overrides(raw)
        return service.get_diagnostic_status(
            db=None,
            persisted_override=persisted, strm_v2_override=strm_v2,
            active_overrides_override=active_overrides,
        )
    return service.get_diagnostic_status(db=None)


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


def _noop_optional_db() -> None:
    return None


@router.get("/bundle", dependencies=[Depends(require_permissions_scoped(USER_WRITE))])
def download_diagnostics_bundle(
    request: Request,
    current: CurrentUser = Depends(get_current_user_scoped),
    db: Session | None = Depends(_noop_optional_db),
) -> FileResponse:
    """Phase 4-3 (C-07): 诊断包打包脱离长 get_db，改短生命周期 session_scope 防长 I/O 占池。"""
    def _run_with_db(active_db: Session) -> tuple[Any, str, int]:
        tmp_p, fname, sz = service.build_diagnostic_bundle_file(active_db)
        try:
            audit.write_audit_log(
                active_db,
                actor_user_id=current.user.id,
                action="diagnostics.bundle_download",
                target_type="system",
                target_id=fname,
                detail=json.dumps({"bytes": sz}, ensure_ascii=False),
                ip=get_client_ip(request),
                user_agent=request.headers.get("user-agent"),
                success=True,
            )
            active_db.commit()
        except Exception:
            service.cleanup_temp_bundle_file(tmp_p)
            raise
        return tmp_p, fname, sz

    if db is not None:
        tmp_path, filename, size_bytes = _run_with_db(db)
    else:
        overrides = getattr(getattr(request, "app", None), "dependency_overrides", None) or {}
        override_get_db = overrides.get(get_db)
        if callable(override_get_db):
            gen = override_get_db()
            ov_db = next(gen)
            try:
                tmp_path, filename, size_bytes = _run_with_db(ov_db)
            finally:
                next(gen, None)
        else:
            with session_scope(auto_commit=False) as scoped_db:
                tmp_path, filename, size_bytes = _run_with_db(scoped_db)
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

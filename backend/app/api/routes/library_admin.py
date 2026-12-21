"""v2.26.0 A/C/B 的后台管理接口。

- `POST /api/library-admin/delete`     作品级删除（dry_run 默认 true）
- `GET  /api/library-admin/emby-drift` Emby 反向对账（只报告）
- `GET  /api/library-admin/emby-webhook`       读取 webhook 配置（token 脱敏）
- `PUT  /api/library-admin/emby-webhook`       更新 webhook 配置
- `POST /api/library-admin/migrate`            F-152 入库搬迁（dry_run 默认 true）
- `GET  /api/library-admin/migrate`            最近搬迁任务
- `GET  /api/library-admin/migrate/{job_id}`   搬迁进度（内部刷新）
- `POST /api/library-admin/migrate/{job_id}/cancel` 取消搬迁
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, require_permissions, get_current_user_scoped, require_permissions_scoped
from app.core.net_safety import get_client_ip
from app.core.permissions import TASK_READ, TASK_WRITE
from app.db.session import get_db, session_scope
from app.services import audit
from app.services.emby_drift import build_emby_drift_report, reconcile_emby_drift
from app.services.emby_webhook import masked_config, update_emby_webhook_config
from app.services import library_migrate
from app.services.library_delete import delete_work

router = APIRouter()


class LibraryDeleteIn(BaseModel):
    work_path: str = Field(min_length=2, max_length=1024, description="作品级网盘路径，如 /媒体库/电视剧/未分类/作品名")
    account_name: str = Field(default="", max_length=128, description="留空=默认账号")
    dry_run: bool = True
    permanent: bool = False
    refresh_emby: bool = True


class EmbyWebhookIn(BaseModel):
    enabled: bool | None = None
    token: str | None = Field(default=None, max_length=128)
    mode: str | None = Field(default=None, max_length=32)
    library_ids: list[str] | None = None
    path_mappings: list[dict[str, str]] | None = None
    debounce_seconds: int | None = Field(default=None, ge=0, le=86400)
    dry_run: bool | None = None


class EmbyDriftReconcileIn(BaseModel):
    action: str = Field(default="refresh_emby", max_length=32, description="refresh_emby | prune_stale_cache")


@router.post("/delete", dependencies=[Depends(require_permissions_scoped(TASK_WRITE))])
def post_library_delete(
    request: Request,
    payload: LibraryDeleteIn,
    current: CurrentUser = Depends(get_current_user_scoped),
) -> dict:
    with session_scope() as db:
        result = delete_work(
            db,
            work_path=payload.work_path,
            account_name=payload.account_name,
            dry_run=payload.dry_run,
            permanent=payload.permanent,
            refresh_emby=payload.refresh_emby,
            deleted_by=str(getattr(current.user, "username", "") or ""),
            trigger="api",
        )
        audit.write_audit_log(
            db,
            actor_user_id=current.user.id,
            action="library_admin.delete",
            target_type="drive_path",
            target_id=payload.work_path,
            ip=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
            success=True,
        )
    return result


@router.get("/emby-drift", dependencies=[Depends(require_permissions(TASK_READ))])
def get_emby_drift(sample_limit: int = 20, db: Session = Depends(get_db)) -> dict:
    return build_emby_drift_report(db, sample_limit=max(1, min(int(sample_limit or 20), 100)))


@router.post("/emby-drift/reconcile", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_emby_drift_reconcile(
    request: Request,
    payload: EmbyDriftReconcileIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    res = reconcile_emby_drift(db, action=payload.action, trigger=str(getattr(current.user, "username", "") or "manual"))
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action=f"library_admin.emby_drift.{payload.action}",
        target_type="emby_drift",
        target_id=payload.action,
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=bool(res.get("ok")),
    )
    db.commit()
    return res


@router.get("/emby-webhook", dependencies=[Depends(require_permissions(TASK_READ))])
def get_emby_webhook(db: Session = Depends(get_db)) -> dict:
    return masked_config(db)


@router.put("/emby-webhook", dependencies=[Depends(require_permissions(TASK_WRITE))])
def put_emby_webhook(
    request: Request,
    payload: EmbyWebhookIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    try:
        cfg = update_emby_webhook_config(db, payload.model_dump(exclude_unset=True))
    except ValueError as exc:
        from app.core.errors import bad_request

        raise bad_request("INVALID_EMBY_WEBHOOK_CONFIG", str(exc)) from exc
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="library_admin.emby_webhook_update",
        target_type="system_config",
        target_id="emby_webhook",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    return {"ok": True, "config": masked_config(db), "enabled": cfg["enabled"]}


__all__ = ["router"]

class MigrateIn(BaseModel):
    work_path: str = Field(min_length=2, max_length=512)
    src_account_name: str = Field(default="", max_length=128)
    dst_account_name: str = Field(default="", max_length=128)
    dst_path: str = Field(default="", max_length=512)
    switch_strm: bool = True
    delete_src: bool = False
    conflict_policy: str = Field(default="skip", max_length=16)
    transfer_backend: str = Field(default="native", max_length=16, description="native（默认，自研直传）| dl302")
    dry_run: bool = True


@router.post("/migrate", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_library_migrate(
    payload: MigrateIn,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    result = library_migrate.submit(
        db,
        work_path=payload.work_path,
        src_account_name=payload.src_account_name,
        dst_account_name=payload.dst_account_name,
        dst_path=payload.dst_path,
        switch_strm=payload.switch_strm,
        delete_src=payload.delete_src,
        conflict_policy=payload.conflict_policy,
        transfer_backend=payload.transfer_backend,
        dry_run=payload.dry_run,
        actor=str(getattr(current.user, "username", "") or ""),
    )
    if not payload.dry_run:
        audit.write_audit_log(
            db,
            actor_user_id=current.user.id,
            action="library_migrate.submit",
            target_type="library_work",
            target_id=str(payload.work_path),
            ip=get_client_ip(request),
            user_agent=request.headers.get("user-agent"),
            success=True,
            detail=f"job_id={result.get('job_id')} dst={payload.dst_account_name}",
        )
        db.commit()
    return result


@router.get("/migrate", dependencies=[Depends(require_permissions(TASK_READ))])
def get_library_migrate_jobs(limit: int = 20, db: Session = Depends(get_db)) -> list[dict]:
    return library_migrate.list_jobs(db, limit=limit)


@router.get("/migrate/{job_id}", dependencies=[Depends(require_permissions(TASK_READ))])
def get_library_migrate_job(job_id: int, db: Session = Depends(get_db)) -> dict:
    return library_migrate.refresh_job(db, job_id)


@router.post("/migrate/{job_id}/cancel", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_library_migrate_cancel(
    job_id: int,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    result = library_migrate.cancel_job(db, job_id)
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action="library_migrate.cancel",
        target_type="library_migrate_job",
        target_id=str(job_id),
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return result


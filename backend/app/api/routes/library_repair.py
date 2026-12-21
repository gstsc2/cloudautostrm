"""F-062 库内重整 REST 路由。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps.long_task import long_task
from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.permissions import TASK_READ, TASK_WRITE
from app.db.session import get_db
from app.services import library_repair

router = APIRouter()


class LibraryRepairPreviewIn(BaseModel):
    root: str = Field(default="/媒体库", max_length=512)
    scope: str | None = Field(default=None, max_length=512)
    media_type: str = Field(default="auto", max_length=16)
    account_id: int | None = None
    account_name: str | None = Field(default=None, max_length=128)
    max_items: int = Field(default=200, ge=1, le=1000)
    use_tmdb: bool = True
    ai_enabled: bool = True
    include_variety: bool = False
    variety_mode: str | None = Field(default=None, max_length=24)
    variety_extra_policy: str | None = Field(default=None, max_length=24)
    ignore_path_prior: bool = False
    do_rename: bool = True
    do_move: bool = True
    target_dir: str | None = Field(default=None, max_length=512)
    do_scrape: bool = False
    scrape_overwrite: bool = True
    async_mode: bool = False


class LibraryRepairApplyIn(BaseModel):
    plan_id: int | None = None
    items: list[dict[str, Any]] | None = None
    root: str = Field(default="/媒体库", max_length=512)
    target_dir: str | None = Field(default=None, max_length=512)
    account_id: int | None = None
    account_name: str | None = Field(default=None, max_length=128)
    dry_run: bool = False
    cleanup_empty_dirs: bool = False
    refresh_strm: bool = True
    refresh_emby: bool = False
    do_scrape: bool | None = None
    scrape_overwrite: bool | None = None
    download_images: bool = True
    force: bool = False
    async_mode: bool = False
    rules_generation: int | None = None
    rules_fingerprint: str | None = Field(default=None, max_length=128)
    manually_edited: bool = False


class LibraryRepairRollbackIn(BaseModel):
    refresh_strm: bool = True


@router.get("/state", dependencies=[Depends(require_permissions(TASK_READ))])
def get_state() -> dict[str, Any]:
    return library_repair.get_repair_state()


@router.get("/jobs/{job_id}", dependencies=[Depends(require_permissions(TASK_READ))])
def get_job(job_id: str) -> dict[str, Any]:
    return library_repair.get_library_repair_job(job_id)


@router.post("/jobs/{job_id}/cancel", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_cancel_job(job_id: str) -> dict[str, Any]:
    return library_repair.cancel_library_repair_job(job_id)


@router.post("/preview", dependencies=[Depends(require_permissions(TASK_READ))])
@long_task(module="library_repair", action="preview", budget_s=300.0, task_name="库内重整预览")
def post_preview(
    payload: LibraryRepairPreviewIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    if payload.async_mode:
        return library_repair.submit_library_repair_preview_job(
            root=payload.root,
            scope=payload.scope,
            media_type=payload.media_type,
            account_id=payload.account_id,
            account_name=payload.account_name,
            max_items=payload.max_items,
            use_tmdb=payload.use_tmdb,
            ai_enabled=payload.ai_enabled,
            include_variety=payload.include_variety,
            variety_mode=payload.variety_mode,
            variety_extra_policy=payload.variety_extra_policy,
            ignore_path_prior=payload.ignore_path_prior,
            do_rename=payload.do_rename,
            do_move=payload.do_move,
            target_dir=payload.target_dir,
            do_scrape=payload.do_scrape,
            scrape_overwrite=payload.scrape_overwrite,
        )
    res = library_repair.preview_library_repair(
        db,
        root=payload.root,
        scope=payload.scope,
        media_type=payload.media_type,
        account_id=payload.account_id,
        account_name=payload.account_name,
        max_items=payload.max_items,
        use_tmdb=payload.use_tmdb,
        ai_enabled=payload.ai_enabled,
        include_variety=payload.include_variety,
        variety_mode=payload.variety_mode,
        variety_extra_policy=payload.variety_extra_policy,
        ignore_path_prior=payload.ignore_path_prior,
        do_rename=payload.do_rename,
        do_move=payload.do_move,
        target_dir=payload.target_dir,
        do_scrape=payload.do_scrape,
        scrape_overwrite=payload.scrape_overwrite,
    )
    db.commit()
    return res


@router.post("/apply", dependencies=[Depends(require_permissions(TASK_WRITE))])
@long_task(module="library_repair", action="apply", budget_s=300.0, task_name="库内重整应用")
def post_apply(
    payload: LibraryRepairApplyIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    if payload.async_mode:
        return library_repair.submit_library_repair_apply_job(
            db,
            plan_id=payload.plan_id,
            items=payload.items,
            root=payload.root,
            target_dir=payload.target_dir,
            account_id=payload.account_id,
            account_name=payload.account_name,
            dry_run=payload.dry_run,
            cleanup_empty_dirs=payload.cleanup_empty_dirs,
            refresh_strm=payload.refresh_strm,
            refresh_emby=payload.refresh_emby,
            do_scrape=payload.do_scrape,
            scrape_overwrite=payload.scrape_overwrite,
            download_images=payload.download_images,
            force=payload.force,
            rules_generation=payload.rules_generation,
            rules_fingerprint=payload.rules_fingerprint,
            manually_edited=payload.manually_edited,
        )
    return library_repair.apply_library_repair(
        db,
        plan_id=payload.plan_id,
        items=payload.items,
        root=payload.root,
        target_dir=payload.target_dir,
        account_id=payload.account_id,
        account_name=payload.account_name,
        dry_run=payload.dry_run,
        cleanup_empty_dirs=payload.cleanup_empty_dirs,
        refresh_strm=payload.refresh_strm,
        refresh_emby=payload.refresh_emby,
        do_scrape=payload.do_scrape,
        scrape_overwrite=payload.scrape_overwrite,
        download_images=payload.download_images,
        force=payload.force,
        rules_generation=payload.rules_generation,
        rules_fingerprint=payload.rules_fingerprint,
        manually_edited=payload.manually_edited,
    )


@router.get("/runs", dependencies=[Depends(require_permissions(TASK_READ))])
def get_runs(
    limit: int = Query(default=30, ge=1, le=200),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return {"items": library_repair.list_repair_runs(db, limit=limit)}


@router.get("/runs/{batch_id:int}", dependencies=[Depends(require_permissions(TASK_READ))])
def get_run_detail(batch_id: int, db: Session = Depends(get_db)) -> dict[str, Any]:
    return library_repair.get_repair_run_detail(db, batch_id)


@router.post("/rollback/{batch_id:int}", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_rollback(
    batch_id: int,
    payload: LibraryRepairRollbackIn | None = None,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return library_repair.rollback_library_repair(
        db,
        batch_id,
        refresh_strm=payload.refresh_strm if payload else True,
    )

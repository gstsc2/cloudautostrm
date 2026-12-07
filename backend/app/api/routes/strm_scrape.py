"""独立 STRM 库 NFO 刮削器 API（挂载在 `/api/strm-scrape`）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.net_safety import get_client_ip
from app.core.errors import not_found
from app.core.permissions import TASK_READ, TASK_RUN, TASK_WRITE
from app.db.session import get_db
from app.models.strm_scrape import StrmScrapeItem
from app.schemas.strm_scrape import (
    StrmScrapeCleanOrphansIn,
    StrmScrapeDirOut,
    StrmScrapeItemOut,
    StrmScrapeListOut,
    StrmScrapeLockIn,
    StrmScrapeOrphanOut,
    StrmScrapeProgressOut,
    StrmScrapeRematchIn,
    StrmScrapeRunIn,
    StrmScrapeSummaryOut,
)
from app.services import audit
from app.services.strm_scrape import scraper

router = APIRouter()


def _audit(db: Session, current: CurrentUser, request: Request, *, action: str, target_id: str) -> None:
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action=action,
        target_type="strm_scrape",
        target_id=target_id,
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )


@router.get("/items", response_model=StrmScrapeListOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_scrape_items(
    status: str | None = None,
    media_type: str | None = None,
    dir_prefix: str | None = None,
    q: str | None = None,
    only_missing_nfo: bool = False,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    data = scraper.list_items(
        db,
        status=status,
        media_type=media_type,
        dir_prefix=dir_prefix,
        q=q,
        only_missing_nfo=only_missing_nfo,
        page=page,
        page_size=page_size,
    )
    return StrmScrapeListOut(
        total=data["total"],
        page=data["page"],
        page_size=data["page_size"],
        summary=StrmScrapeSummaryOut(**data["summary"]),
        items=[StrmScrapeItemOut.model_validate(r) for r in data["items"]],
    )


@router.get("/dirs", response_model=list[StrmScrapeDirOut], dependencies=[Depends(require_permissions(TASK_READ))])
def get_scrape_dirs(db: Session = Depends(get_db), current: CurrentUser = Depends(get_current_user)):
    return [StrmScrapeDirOut(**row) for row in scraper.list_dirs(db)]


@router.post("/refresh-index", dependencies=[Depends(require_permissions(TASK_RUN))])
def post_refresh_index(
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    res = scraper.refresh_index(db)
    _audit(db, current, request, action="strm_scrape.refresh_index", target_id="all")
    db.commit()
    return res


@router.post("/run", dependencies=[Depends(require_permissions(TASK_RUN))])
def post_run_scrape(
    request: Request,
    payload: StrmScrapeRunIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if payload.async_mode:
        res = scraper.submit_scrape_job(
            item_ids=payload.item_ids,
            dir_prefix=payload.dir_prefix,
            mode=payload.mode,
            download_images=payload.download_images,
            download_episode_thumbs=payload.download_episode_thumbs,
            auto_refresh_index=payload.auto_refresh_index,
            concurrency=payload.concurrency,
            tmdb_qps=payload.tmdb_qps,
        )
        _audit(db, current, request, action="strm_scrape.run", target_id=payload.dir_prefix or "all")
        db.commit()
        return res

    res = scraper.scrape_items(
        db,
        item_ids=payload.item_ids,
        dir_prefix=payload.dir_prefix,
        mode=payload.mode,
        download_images=payload.download_images,
        download_episode_thumbs=payload.download_episode_thumbs,
        concurrency=payload.concurrency,
        tmdb_qps=payload.tmdb_qps,
    )
    _audit(db, current, request, action="strm_scrape.run", target_id=payload.dir_prefix or "all")
    db.commit()
    return res


@router.post("/stop", dependencies=[Depends(require_permissions(TASK_RUN))])
def post_stop_scrape(current: CurrentUser = Depends(get_current_user)):
    stopped = scraper.request_stop()
    return {"ok": True, "stopped": stopped, "progress": scraper.get_progress()}


@router.get("/progress", response_model=StrmScrapeProgressOut, dependencies=[Depends(require_permissions(TASK_READ))])
def get_scrape_progress(current: CurrentUser = Depends(get_current_user)):
    return StrmScrapeProgressOut(**scraper.get_progress())


@router.post(
    "/items/{item_id:int}/scrape",
    response_model=StrmScrapeItemOut,
    dependencies=[Depends(require_permissions(TASK_RUN))],
)
def post_scrape_one(
    item_id: int,
    request: Request,
    download_images: bool = True,
    download_episode_thumbs: bool = False,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    item, outcome = scraper.scrape_one(
        db,
        item_id,
        mode="overwrite",
        download_images=download_images,
        download_episode_thumbs=download_episode_thumbs,
    )
    if item is None:
        raise not_found("STRM_SCRAPE_ITEM_NOT_FOUND", "刮削条目不存在")
    _audit(db, current, request, action="strm_scrape.item.scrape", target_id=str(item_id))
    db.commit()
    db.refresh(item)
    return StrmScrapeItemOut.model_validate(item)


@router.post(
    "/items/{item_id:int}/rematch",
    response_model=StrmScrapeItemOut,
    dependencies=[Depends(require_permissions(TASK_WRITE))],
)
def post_rematch_item(
    item_id: int,
    request: Request,
    payload: StrmScrapeRematchIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    item, _ = scraper.rematch_item(
        db,
        item_id,
        media_type=payload.media_type,
        tmdb_id=payload.tmdb_id,
        title=payload.title,
        year=payload.year,
        season=payload.season,
        episode=payload.episode,
        lock=payload.lock,
        rescrape=payload.rescrape,
        download_images=payload.download_images,
    )
    if item is None:
        raise not_found("STRM_SCRAPE_ITEM_NOT_FOUND", "刮削条目不存在")
    _audit(db, current, request, action="strm_scrape.item.rematch", target_id=str(item_id))
    db.commit()
    db.refresh(item)
    return StrmScrapeItemOut.model_validate(item)


@router.patch(
    "/items/{item_id:int}/lock",
    response_model=StrmScrapeItemOut,
    dependencies=[Depends(require_permissions(TASK_WRITE))],
)
def patch_lock_item(
    item_id: int,
    request: Request,
    payload: StrmScrapeLockIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    item = db.get(StrmScrapeItem, item_id)
    if item is None:
        raise not_found("STRM_SCRAPE_ITEM_NOT_FOUND", "刮削条目不存在")
    item.locked = bool(payload.locked)
    _audit(db, current, request, action="strm_scrape.item.lock", target_id=str(item_id))
    db.commit()
    db.refresh(item)
    return StrmScrapeItemOut.model_validate(item)


@router.get("/orphans", response_model=list[StrmScrapeOrphanOut], dependencies=[Depends(require_permissions(TASK_READ))])
def get_orphans(db: Session = Depends(get_db), current: CurrentUser = Depends(get_current_user)):
    return [StrmScrapeOrphanOut(**row) for row in scraper.scan_orphans(db)]


@router.post("/orphans/clean", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_clean_orphans(
    request: Request,
    payload: StrmScrapeCleanOrphansIn | None = None,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    res = scraper.clean_orphans(db, rel_paths=payload.rel_paths if payload else None)
    _audit(db, current, request, action="strm_scrape.orphans.clean", target_id="all")
    db.commit()
    return res

"""独立 STRM 库 NFO 刮削器 API（挂载在 `/api/strm-scrape`）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.orm import Session

from app.core.deps import (
    CurrentUser,
    get_current_user,
    get_current_user_scoped,
    require_permissions,
    require_permissions_scoped,
)
from app.core.net_safety import get_client_ip
from app.core.errors import bad_request, not_found
from app.core.permissions import TASK_READ, TASK_RUN, TASK_WRITE
from app.db.session import get_db
from app.models.strm_scrape import StrmScrapeItem
from app.schemas.strm_scrape import (
    StrmScrapeAiApplyIn,
    StrmScrapeAiApplyOut,
    StrmScrapeAiPreviewIn,
    StrmScrapeAiPreviewOut,
    StrmScrapeBatchLockIn,
    StrmScrapeBatchLockOut,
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
from app.services.strm_scrape import ai_assist, item_ops, scraper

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
    status: str | None = Query(default=None, max_length=64),
    media_type: str | None = Query(default=None, max_length=32),
    dir_prefix: str | None = Query(default=None, max_length=512),
    q: str | None = Query(default=None, max_length=200),
    only_missing_nfo: bool = False,
    locked: bool | None = None,
    identify_source: str | None = Query(default=None, max_length=32),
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
        locked=locked,
        identify_source=identify_source,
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
    from app.services._parts_b7_fix3.scrape import batch_query

    batch_query(db, payload.item_ids, payload.dir_prefix, payload.statuses, payload.only_missing_nfo, payload.q)
    if payload.async_mode:
        res = scraper.submit_scrape_job(
            item_ids=payload.item_ids,
            dir_prefix=payload.dir_prefix,
            statuses=payload.statuses,
            only_missing_nfo=bool(payload.only_missing_nfo),
            q=payload.q,
            mode=payload.mode,
            download_images=payload.download_images,
            download_episode_thumbs=payload.download_episode_thumbs,
            notify_emby=payload.notify_emby,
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
        statuses=payload.statuses,
        only_missing_nfo=bool(payload.only_missing_nfo),
        q=payload.q,
        mode=payload.mode,
        download_images=payload.download_images,
        download_episode_thumbs=payload.download_episode_thumbs,
        notify_emby=payload.notify_emby,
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
    notify_emby: bool = True,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    item, outcome = scraper.scrape_one(
        db,
        item_id,
        mode="overwrite",
        download_images=download_images,
        download_episode_thumbs=download_episode_thumbs,
        notify_emby=notify_emby,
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
        apply_to_dir=bool(payload.apply_to_dir),
    )
    if item is None:
        raise not_found("STRM_SCRAPE_ITEM_NOT_FOUND", "刮削条目不存在")
    applied_cnt = int(getattr(item, "_applied_count", 1) or 1)
    deferred_rescrape = bool(getattr(item, "_deferred_rescrape", False))
    _audit(db, current, request, action="strm_scrape.item.rematch", target_id=str(item_id))
    db.commit()
    db.refresh(item)
    out = StrmScrapeItemOut.model_validate(item)
    out.applied_count = applied_cnt
    out.deferred_rescrape = deferred_rescrape
    return out


@router.post(
    "/ai-preview",
    response_model=StrmScrapeAiPreviewOut,
    dependencies=[Depends(require_permissions_scoped(TASK_RUN))],
)
def post_ai_preview(
    payload: StrmScrapeAiPreviewIn,
    _current: CurrentUser = Depends(get_current_user_scoped),
):
    """v2.58.2: 纯只读 AI 兜底预览（零长 DB 会话、按作品目录聚合、不改任何本地 NFO 与数据库行）。"""
    res = ai_assist.preview_ai_fallback(
        item_ids=payload.item_ids,
        dir_prefix=payload.dir_prefix,
        statuses=payload.statuses,
        q=payload.q,
        only_missing_nfo=payload.only_missing_nfo,
        max_works=payload.max_works,
    )
    return StrmScrapeAiPreviewOut(**res)


@router.post(
    "/ai-apply",
    response_model=StrmScrapeAiApplyOut,
    dependencies=[Depends(require_permissions(TASK_WRITE, TASK_RUN))],
)
def post_ai_apply(
    request: Request,
    payload: StrmScrapeAiApplyIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """v2.58.2: 将用户在 AI 兜底预览中明确同意的作品写入索引并排队补全 NFO 与海报。"""
    approvals_raw = [a.model_dump() for a in payload.approvals]
    audited = {"done": False}

    def _write_apply_audit(works: int, items_cnt: int) -> None:
        if audited["done"]:
            return
        _audit(
            db,
            current,
            request,
            action="strm_scrape.ai.apply",
            target_id=f"works:{works},items:{items_cnt}",
        )
        audited["done"] = True

    res = ai_assist.apply_ai_fallback_approvals(
        db,
        approvals=approvals_raw,
        missed_item_ids=payload.missed_item_ids,
        download_images=payload.download_images,
        download_episode_thumbs=payload.download_episode_thumbs,
        notify_emby=payload.notify_emby,
        concurrency=payload.concurrency,
        tmdb_qps=payload.tmdb_qps,
        start_scrape=payload.start_scrape,
        before_commit=_write_apply_audit,
    )
    if res["applied_items"] <= 0:
        raise bad_request("STRM_SCRAPE_AI_EMPTY_APPROVALS", res.get("message") or "请至少同意 1 部有效的作品后再补全")
    if not payload.start_scrape:
        db.commit()
    return StrmScrapeAiApplyOut(**res)


@router.post(
    "/items/batch-lock",
    response_model=StrmScrapeBatchLockOut,
    dependencies=[Depends(require_permissions(TASK_WRITE))],
)
def post_batch_lock_items(
    request: Request,
    payload: StrmScrapeBatchLockIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    valid_ids = sorted({int(x) for x in payload.item_ids if isinstance(x, int) and x > 0})
    if not valid_ids:
        raise bad_request("STRM_SCRAPE_INVALID_IDS", "请至少勾选 1 个有效的刮削条目")
    updated = item_ops.batch_lock_scrape_items(db, item_ids=valid_ids, locked=bool(payload.locked))
    _audit(
        db,
        current,
        request,
        action="strm_scrape.items.batch_lock",
        target_id=f"{'lock' if payload.locked else 'unlock'}:{updated}",
    )
    db.commit()
    return StrmScrapeBatchLockOut(ok=True, updated=updated, locked=bool(payload.locked))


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

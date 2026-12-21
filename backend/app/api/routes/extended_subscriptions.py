"""F-064a / F-064b / F-064c: 关键词 / RSS / TMDB 订阅 REST 路由。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, get_current_user_scoped, require_permissions, require_permissions_scoped
from app.core.net_safety import get_client_ip
from app.core.permissions import TASK_READ, TASK_WRITE
from app.db.session import get_db
from app.services import extended_subscriptions as svc

router = APIRouter()


class KeywordSubIn(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    enabled: bool = True
    keywords: list[str] = Field(default_factory=list)
    match_mode: str = Field(default="any", max_length=16)
    exclude: list[str] = Field(default_factory=list)
    drive_types: list[str] = Field(default_factory=list)
    min_size_gb: float = Field(default=0.0, ge=0.0)
    max_size_gb: float = Field(default=0.0, ge=0.0)
    quality: list[str] = Field(default_factory=list)
    interval_minutes: int = Field(default=120, ge=15, le=10080)
    top_n: int = Field(default=5, ge=1, le=50)
    auto_create_task: bool = False
    task_defaults: dict[str, Any] = Field(default_factory=dict)


class KeywordSubPatchIn(BaseModel):
    name: str | None = Field(default=None, max_length=255)
    enabled: bool | None = None
    keywords: list[str] | None = None
    match_mode: str | None = Field(default=None, max_length=16)
    exclude: list[str] | None = None
    drive_types: list[str] | None = None
    min_size_gb: float | None = Field(default=None, ge=0.0)
    max_size_gb: float | None = Field(default=None, ge=0.0)
    quality: list[str] | None = None
    interval_minutes: int | None = Field(default=None, ge=15, le=10080)
    top_n: int | None = Field(default=None, ge=1, le=50)
    auto_create_task: bool | None = None
    task_defaults: dict[str, Any] | None = None


class RssSubIn(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    enabled: bool = True
    feed_url: str = Field(min_length=1, max_length=512)
    include_regex: str | None = Field(default=None, max_length=512)
    exclude_regex: str | None = Field(default=None, max_length=512)
    title_template: str | None = Field(default=None, max_length=512)
    interval_minutes: int = Field(default=60, ge=15, le=10080)
    auto_create_task: bool = False
    task_defaults: dict[str, Any] = Field(default_factory=dict)


class RssSubPatchIn(BaseModel):
    name: str | None = Field(default=None, max_length=255)
    enabled: bool | None = None
    feed_url: str | None = Field(default=None, max_length=512)
    include_regex: str | None = Field(default=None, max_length=512)
    exclude_regex: str | None = Field(default=None, max_length=512)
    title_template: str | None = Field(default=None, max_length=512)
    interval_minutes: int | None = Field(default=None, ge=15, le=10080)
    auto_create_task: bool | None = None
    task_defaults: dict[str, Any] | None = None


class TmdbSubIn(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    enabled: bool = True
    kind: str = Field(default="discover", max_length=32)
    media_type: str = Field(default="tv", max_length=16)
    params: dict[str, Any] = Field(default_factory=dict)
    sort_by: str = Field(default="popularity.desc", max_length=64)
    min_vote: float = Field(default=0.0, ge=0.0, le=10.0)
    min_vote_count: int = Field(default=0, ge=0)
    year_from: int | None = None
    year_to: int | None = None
    top_n: int = Field(default=10, ge=1, le=50)
    interval_minutes: int = Field(default=360, ge=30, le=10080)
    auto_create_task: bool = False
    task_defaults: dict[str, Any] = Field(default_factory=dict)


class TmdbSubPatchIn(BaseModel):
    name: str | None = Field(default=None, max_length=255)
    enabled: bool | None = None
    kind: str | None = Field(default=None, max_length=32)
    media_type: str | None = Field(default=None, max_length=16)
    params: dict[str, Any] | None = None
    sort_by: str | None = Field(default=None, max_length=64)
    min_vote: float | None = Field(default=None, ge=0.0, le=10.0)
    min_vote_count: int | None = Field(default=None, ge=0)
    year_from: int | None = None
    year_to: int | None = None
    top_n: int | None = Field(default=None, ge=1, le=50)
    interval_minutes: int | None = Field(default=None, ge=30, le=10080)
    auto_create_task: bool | None = None
    task_defaults: dict[str, Any] | None = None


class ExtendedSubItemCreateTaskIn(BaseModel):
    source: str = Field(min_length=1, max_length=32)
    subscription_id: int = Field(ge=1)
    title: str = Field(min_length=1, max_length=512)
    media_type: str = Field(default="tv", max_length=16)
    tmdb_id: int | None = None
    shareurl: str | None = Field(default=None, max_length=1024)
    rss_item_id: int | None = None
    match_index: int | None = None


# ---- Keyword Subscriptions ----

@router.get("/keyword", dependencies=[Depends(require_permissions(TASK_READ))])
def get_keyword_subs(db: Session = Depends(get_db)) -> dict[str, Any]:
    return {"items": svc.list_keyword_subscriptions(db)}


@router.post("/keyword", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_keyword_sub(
    payload: KeywordSubIn, request: Request,
    current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db),
) -> dict[str, Any]:
    item = svc.create_keyword_subscription(db, payload.model_dump(), actor=current.user, ip=get_client_ip(request))
    db.commit()
    return item


@router.patch("/keyword/{sub_id:int}", dependencies=[Depends(require_permissions(TASK_WRITE))])
def patch_keyword_sub(
    sub_id: int, payload: KeywordSubPatchIn, request: Request,
    current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db),
) -> dict[str, Any]:
    item = svc.update_keyword_subscription(
        db, sub_id, payload.model_dump(exclude_unset=True), actor=current.user, ip=get_client_ip(request),
    )
    db.commit()
    return item


@router.delete("/keyword/{sub_id:int}", dependencies=[Depends(require_permissions(TASK_WRITE))])
def del_keyword_sub(
    sub_id: int, request: Request,
    current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db),
) -> dict[str, Any]:
    svc.delete_keyword_subscription(db, sub_id, actor=current.user, ip=get_client_ip(request))
    db.commit()
    return {"ok": True}


@router.post("/keyword/{sub_id:int}/run", dependencies=[Depends(require_permissions_scoped(TASK_WRITE))])
def post_run_keyword_sub(sub_id: int, current: CurrentUser = Depends(get_current_user_scoped)) -> dict[str, Any]:
    return svc.run_keyword_subscription(None, sub_id, trigger="manual")


# ---- RSS / Atom Subscriptions ----

@router.get("/rss", dependencies=[Depends(require_permissions(TASK_READ))])
def get_rss_subs(db: Session = Depends(get_db)) -> dict[str, Any]:
    return {"items": svc.list_rss_subscriptions(db)}


@router.post("/rss", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_rss_sub(payload: RssSubIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    item = svc.create_rss_subscription(db, payload.model_dump())
    db.commit()
    return item


@router.patch("/rss/{sub_id:int}", dependencies=[Depends(require_permissions(TASK_WRITE))])
def patch_rss_sub(sub_id: int, payload: RssSubPatchIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    item = svc.update_rss_subscription(db, sub_id, payload.model_dump(exclude_unset=True))
    db.commit()
    return item


@router.delete("/rss/{sub_id:int}", dependencies=[Depends(require_permissions(TASK_WRITE))])
def del_rss_sub(sub_id: int, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    svc.delete_rss_subscription(db, sub_id)
    db.commit()
    return {"ok": True}


@router.post("/rss/{sub_id:int}/sync", dependencies=[Depends(require_permissions_scoped(TASK_WRITE))])
def post_sync_rss_sub(sub_id: int, current: CurrentUser = Depends(get_current_user_scoped)) -> dict[str, Any]:
    return svc.sync_rss_subscription(None, sub_id, trigger="manual")


@router.get("/rss/{sub_id:int}/items", dependencies=[Depends(require_permissions(TASK_READ))])
def get_rss_sub_items(sub_id: int, limit: int = Query(default=50, ge=1, le=200), db: Session = Depends(get_db)) -> dict[str, Any]:
    return {"items": svc.list_rss_items(db, sub_id, limit=limit)}


# ---- TMDB Subscriptions ----

@router.get("/tmdb", dependencies=[Depends(require_permissions(TASK_READ))])
def get_tmdb_subs(db: Session = Depends(get_db)) -> dict[str, Any]:
    return {"items": svc.list_tmdb_subscriptions(db)}


@router.post("/tmdb", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_tmdb_sub(payload: TmdbSubIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    item = svc.create_tmdb_subscription(db, payload.model_dump())
    db.commit()
    return item


@router.patch("/tmdb/{sub_id:int}", dependencies=[Depends(require_permissions(TASK_WRITE))])
def patch_tmdb_sub(sub_id: int, payload: TmdbSubPatchIn, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    item = svc.update_tmdb_subscription(db, sub_id, payload.model_dump(exclude_unset=True))
    db.commit()
    return item


@router.delete("/tmdb/{sub_id:int}", dependencies=[Depends(require_permissions(TASK_WRITE))])
def del_tmdb_sub(sub_id: int, current: CurrentUser = Depends(get_current_user), db: Session = Depends(get_db)) -> dict[str, Any]:
    svc.delete_tmdb_subscription(db, sub_id)
    db.commit()
    return {"ok": True}


@router.post("/tmdb/{sub_id:int}/sync", dependencies=[Depends(require_permissions_scoped(TASK_WRITE))])
def post_sync_tmdb_sub(sub_id: int, current: CurrentUser = Depends(get_current_user_scoped)) -> dict[str, Any]:
    return svc.sync_tmdb_subscription(None, sub_id, trigger="manual")


@router.post("/extended/create-task", dependencies=[Depends(require_permissions(TASK_WRITE))])
def post_extended_sub_create_task(
    payload: ExtendedSubItemCreateTaskIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    res = svc.create_task_for_extended_sub_item(
        db,
        source=payload.source,
        subscription_id=payload.subscription_id,
        title=payload.title,
        media_type=payload.media_type,
        tmdb_id=payload.tmdb_id,
        shareurl=payload.shareurl,
        rss_item_id=payload.rss_item_id,
        match_index=payload.match_index,
    )
    db.commit()
    return res

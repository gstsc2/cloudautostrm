"""豆瓣订阅 + MoviePilot 订阅对接 API（挂载在 `/api/subscriptions`）。"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Body, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.net_safety import get_client_ip
from app.core.errors import not_found
from app.core.permissions import TASK_READ, TASK_RUN, TASK_WRITE
from app.db.session import get_db
from app.models.subscriptions import DoubanSubscription, DoubanSubscriptionItem, MoviePilotSubscription
from app.schemas.subscriptions import (
    DoubanSubCreateIn,
    DoubanSubItemOut,
    DoubanSubOut,
    DoubanSubUpdateIn,
    MoviePilotPullIn,
    MoviePilotSubCreateIn,
    MoviePilotSubOut,
    MoviePilotSubUpdateIn,
)
from app.services import audit
from app.services import subscriptions as sub_service

router = APIRouter()


def _audit(db: Session, current: CurrentUser, request: Request, *, action: str, target_type: str, target_id: str) -> None:
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action=action,
        target_type=target_type,
        target_id=target_id,
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )


# ---------------------------------------------------------------- 豆瓣订阅


@router.get("/douban", response_model=list[DoubanSubOut], dependencies=[Depends(require_permissions(TASK_READ))])
def list_douban_subs(db: Session = Depends(get_db), current: CurrentUser = Depends(get_current_user)):
    rows = db.scalars(select(DoubanSubscription).order_by(DoubanSubscription.id.desc())).all()
    return [DoubanSubOut.model_validate(r) for r in rows]


@router.post("/douban", response_model=DoubanSubOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def create_douban_sub(
    request: Request,
    payload: DoubanSubCreateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = DoubanSubscription(**payload.model_dump())
    db.add(row)
    db.flush()
    _audit(db, current, request, action="subscription.douban.create", target_type="douban_subscription", target_id=str(row.id))
    db.commit()
    db.refresh(row)
    return DoubanSubOut.model_validate(row)


@router.patch("/douban/{sub_id:int}", response_model=DoubanSubOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def update_douban_sub(
    sub_id: int,
    request: Request,
    payload: DoubanSubUpdateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = db.get(DoubanSubscription, sub_id)
    if row is None:
        raise not_found("DOUBAN_SUB_NOT_FOUND", "豆瓣订阅不存在")
    for k, v in payload.model_dump(exclude_unset=True).items():
        setattr(row, k, v)
    _audit(db, current, request, action="subscription.douban.update", target_type="douban_subscription", target_id=str(sub_id))
    db.commit()
    db.refresh(row)
    return DoubanSubOut.model_validate(row)


@router.delete("/douban/{sub_id:int}", dependencies=[Depends(require_permissions(TASK_WRITE))])
def delete_douban_sub(
    sub_id: int,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = db.get(DoubanSubscription, sub_id)
    if row is None:
        raise not_found("DOUBAN_SUB_NOT_FOUND", "豆瓣订阅不存在")
    db.delete(row)
    _audit(db, current, request, action="subscription.douban.delete", target_type="douban_subscription", target_id=str(sub_id))
    db.commit()
    return {"ok": True}


@router.post("/douban/{sub_id:int}/sync", dependencies=[Depends(require_permissions(TASK_RUN))])
def sync_douban_sub(
    sub_id: int,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = db.get(DoubanSubscription, sub_id)
    if row is None:
        raise not_found("DOUBAN_SUB_NOT_FOUND", "豆瓣订阅不存在")
    res = sub_service.sync_douban_subscription(db, row)
    _audit(db, current, request, action="subscription.douban.sync", target_type="douban_subscription", target_id=str(sub_id))
    db.commit()
    return res


@router.get("/douban/{sub_id:int}/items", response_model=list[DoubanSubItemOut], dependencies=[Depends(require_permissions(TASK_READ))])
def list_douban_sub_items(sub_id: int, db: Session = Depends(get_db), current: CurrentUser = Depends(get_current_user)):
    row = db.get(DoubanSubscription, sub_id)
    if row is None:
        raise not_found("DOUBAN_SUB_NOT_FOUND", "豆瓣订阅不存在")
    items = db.scalars(
        select(DoubanSubscriptionItem)
        .where(DoubanSubscriptionItem.subscription_id == sub_id)
        .order_by(DoubanSubscriptionItem.id.desc())
    ).all()
    return [DoubanSubItemOut.model_validate(it) for it in items]


@router.post("/douban/items/{item_id:int}/create-task", dependencies=[Depends(require_permissions(TASK_WRITE))])
def douban_item_create_task(
    item_id: int,
    request: Request,
    payload: dict[str, Any] | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    item = db.get(DoubanSubscriptionItem, item_id)
    if item is None:
        raise not_found("DOUBAN_ITEM_NOT_FOUND", "豆瓣订阅条目不存在")
    body = payload or {}
    res = sub_service.create_task_for_douban_item(
        db,
        item,
        shareurl=body.get("shareurl") or body.get("share_url"),
        savepath=body.get("savepath"),
        account_name=body.get("account_name"),
    )
    _audit(db, current, request, action="subscription.douban.create_task", target_type="douban_subscription_item", target_id=str(item_id))
    db.commit()
    return res


@router.post("/douban/sync-due", dependencies=[Depends(require_permissions(TASK_RUN))])
def sync_due_douban_subs(
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    res = sub_service.run_due_douban_subscriptions(db)
    _audit(db, current, request, action="subscription.douban.sync_due", target_type="douban_subscription", target_id="due")
    db.commit()
    return {"ok": True, **res}


# ---------------------------------------------------------------- MoviePilot 订阅


@router.get("/moviepilot", response_model=list[MoviePilotSubOut], dependencies=[Depends(require_permissions(TASK_READ))])
def list_mp_subs(state: str | None = None, db: Session = Depends(get_db), current: CurrentUser = Depends(get_current_user)):
    stmt = select(MoviePilotSubscription)
    if state and state.strip():
        stmt = stmt.where(MoviePilotSubscription.state == state.strip())
    rows = db.scalars(stmt.order_by(MoviePilotSubscription.id.desc())).all()
    return [MoviePilotSubOut.model_validate(r) for r in rows]


@router.post("/moviepilot", response_model=MoviePilotSubOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def create_mp_sub(
    request: Request,
    payload: MoviePilotSubCreateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row, _ = sub_service.upsert_moviepilot_subscription(db, payload.model_dump())
    _audit(db, current, request, action="subscription.moviepilot.create", target_type="moviepilot_subscription", target_id=str(row.id))
    db.commit()
    db.refresh(row)
    return MoviePilotSubOut.model_validate(row)


@router.patch("/moviepilot/{sub_id:int}", response_model=MoviePilotSubOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def update_mp_sub(
    sub_id: int,
    request: Request,
    payload: MoviePilotSubUpdateIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = db.get(MoviePilotSubscription, sub_id)
    if row is None:
        raise not_found("MOVIEPILOT_SUB_NOT_FOUND", "MoviePilot 订阅不存在")
    data = payload.model_dump(exclude_unset=True)
    if "filter" in data:
        flt = data.pop("filter")
        row.filter_json = json.dumps(flt, ensure_ascii=False) if flt else None
    for k, v in data.items():
        setattr(row, k, v)
    _audit(db, current, request, action="subscription.moviepilot.update", target_type="moviepilot_subscription", target_id=str(sub_id))
    db.commit()
    db.refresh(row)
    return MoviePilotSubOut.model_validate(row)


@router.delete("/moviepilot/{sub_id:int}", dependencies=[Depends(require_permissions(TASK_WRITE))])
def delete_mp_sub(
    sub_id: int,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = db.get(MoviePilotSubscription, sub_id)
    if row is None:
        raise not_found("MOVIEPILOT_SUB_NOT_FOUND", "MoviePilot 订阅不存在")
    db.delete(row)
    _audit(db, current, request, action="subscription.moviepilot.delete", target_type="moviepilot_subscription", target_id=str(sub_id))
    db.commit()
    return {"ok": True}


@router.post("/moviepilot/pull", dependencies=[Depends(require_permissions(TASK_RUN))])
def pull_mp_subs(
    request: Request,
    payload: MoviePilotPullIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    res = sub_service.pull_moviepilot_subscriptions(
        db,
        base_url=payload.base_url,
        api_token=payload.api_token,
        target_account_name=payload.target_account_name,
        savepath=payload.savepath,
    )
    _audit(db, current, request, action="subscription.moviepilot.pull", target_type="moviepilot_subscription", target_id="pull")
    db.commit()
    return res


@router.post("/moviepilot/webhook", response_model=MoviePilotSubOut, dependencies=[Depends(require_permissions(TASK_WRITE))])
def mp_webhook(
    payload: dict[str, Any],
    db: Session = Depends(get_db),
    current: CurrentUser = Depends(get_current_user),
):
    row, _ = sub_service.upsert_moviepilot_subscription(db, payload)
    db.commit()
    db.refresh(row)
    return MoviePilotSubOut.model_validate(row)


@router.post("/moviepilot/{sub_id:int}/create-task", dependencies=[Depends(require_permissions(TASK_WRITE))])
def mp_sub_create_task(
    sub_id: int,
    request: Request,
    payload: dict[str, Any] | None = Body(default=None),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    sub = db.get(MoviePilotSubscription, sub_id)
    if sub is None:
        raise not_found("MOVIEPILOT_SUB_NOT_FOUND", "MoviePilot 订阅不存在")
    body = payload or {}
    res = sub_service.create_task_for_moviepilot_sub(
        db,
        sub,
        shareurl=body.get("shareurl") or body.get("share_url"),
        savepath=body.get("savepath"),
        account_name=body.get("account_name"),
    )
    _audit(db, current, request, action="subscription.moviepilot.create_task", target_type="moviepilot_subscription", target_id=str(sub_id))
    db.commit()
    return res
